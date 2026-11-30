"""Use retained racecard and public result bytes with an isolated Git and test recipients."""
from argparse import ArgumentParser
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from subprocess import DEVNULL, check_output
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_note_feed as feed, keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import API
from race_ai.keirin_note_view import attach_archive, canonical, import_site
from research.chatgpt_dt_r1.public_card_replay import card_from_kdreams
from research.chatgpt_dt_r1.policy import clock
from scripts import keirin_dt_r1_note_settle as reader
from scripts.keirin_capture_public_two_sources import SCHEMA as CAPTURE_SCHEMA
from scripts.keirin_dt_r1_note_forecast import freeze_note_forecasts
from scripts.keirin_note_feed_cycle import _emit_dt_r1_forecast_marker, source_archive
from scripts.keirin_publish_result_unread import _source
from scripts.keirin_publish_secondary_context import INPUT_COLLECTION_SCHEMA
from tests.test_keirin_dt_r1_note_archive import LocalStore

DAY = '2026-11-28'
RESULT_PIN = 'a933eab80cbeb8248b9d6dc6bd3b291445f66a14'
RUN_ID = '765'
JOB_ID = '766'


def zulu(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00','Z')


def results_reader():
    documents={}
    for field in ('rosters','results'):
        raw=check_output(['gh','api','-H','Accept: application/vnd.github.raw+json',
                          f'repos/haji84/RACE-AI/contents/{field}/{DAY}.json?ref={RESULT_PIN}'],timeout=22)
        documents[field]=sha256(raw).hexdigest(),json.loads(raw)
    return RESULT_PIN,documents


def run(repo,saved):
    started=monotonic()
    with TemporaryDirectory(prefix='dt-r1-note-local-roundtrip-') as folder:
        root=Path(folder)
        database,remote,private=(root/'git',root/'remote.git',root/'capture')
        (private/'raw').mkdir(parents=True,mode=0o700)
        private.chmod(0o700)
        check_output(['git','init','--bare',str(remote)],stderr=DEVNULL)
        check_output(['git','init',str(database)],stderr=DEVNULL)
        check_output(['git','remote','add','origin',str(remote)],cwd=database)
        vault=LocalStore(database)
        baseline=vault.commit({f'references/{DAY}.json':b'fixture baseline'},None)
        vault.push(baseline,None)
        receipt_manifest=(saved/'cards-observed.json').read_bytes()
        observations=json.loads(receipt_manifest)
        cards,receipts=[],[]
        for row in observations:
            rid,rc=row['race_id'],row['kdreams_receipt']
            raw,url=_source(saved,rc,generated_at=datetime.now(timezone.utc))
            source=card_from_kdreams(rid,raw,rc)
            (private/'raw'/f"{rc['bytes_sha256']}.html").write_bytes(raw)
            cards.append(dict(race_id=rid,kdreams_url=url,netkeirin_url='https://keirin.netkeiba.com/race/entry/?race_id='+rid,
                              cutoff_hint=source['published_cutoff_at']))
            receipts.append(rc)
        first=min(clock(r['captured_at']) for r in receipts)
        last=max(clock(r['captured_at']) for r in receipts)
        imported=last+timedelta(seconds=20)
        note_time=imported+timedelta(seconds=1)
        calculated=note_time+timedelta(seconds=3)
        frozen=calculated+timedelta(seconds=3)
        logged=frozen+timedelta(seconds=1)
        manifest=dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,source_receipts=receipts,daily_coverage={},
            source_manifest=dict(schema=CAPTURE_SCHEMA,day_jst=DAY,source_use_scope='OWNER_PERSONAL_RESEARCH_ONLY',races=cards),
            safe_report=dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,provider_denied=False,captured_race_ids=[],priority_window_race_ids=[]))
        dated=private/'data'/DAY
        dated.mkdir(parents=True)
        (dated/'manifest.json').write_bytes(canonical(manifest))
        (dated/'reference_AB.json').write_bytes(b'[]')
        revision=check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
        note=import_site(private,source_commit=revision,clock=lambda:imported)
        note.update(scope='OWNER_MATCHED_SOURCE_RESEARCH_REFRESH',source_site=None,
                    source_profile='owner-imported-kdreams-netkeirin-20261120',actual_four_model_forecast_saved=False)
        note=attach_archive(note,'source-inputs.tar.gz',source_archive(private))
        recipient=feed.create_recipient(root/'test-note-owner')['public']
        snapshot=feed.seal_snapshot(note,recipient,kind='research',clock=lambda:note_time)
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        pem=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        fingerprint=sha256(key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
        public_key=root/'fixture-owner.pub'
        public_key.write_bytes(pub)
        with (patch.object(feed.NoteFeedGit,'_remote',return_value='origin'),
              patch.object(codec.storage,'PINNED_OWNER_SPKI_SHA256',fingerprint),
              patch('scripts.keirin_dt_r1_note_forecast.OWNER_PUBLIC_KEY',str(public_key))):
            saved_note=feed.publish_snapshot(feed.NoteFeedGit(database),recipient,snapshot,expected_parent=None)
            note_commit=saved_note['source_commit']
            clocks=iter((calculated,frozen))
            new=freeze_note_forecasts(repo,private,note,snapshot['entry'],source_note_commit=note_commit,
                                      clock=lambda:next(clocks),store=vault)
            assert new['new_forecasts']==len(cards)==7
            logged_value=StringIO()
            with redirect_stdout(logged_value):
                _emit_dt_r1_forecast_marker(day=DAY,source_commit=revision,source_note_commit=note_commit,
                    source_note_cipher_sha256=snapshot['entry']['cipher_sha256'],observed_races=len(cards),
                    forecast=new,run_id=RUN_ID,run_attempt='1')
            api_run='/actions/runs/'+RUN_ID
            api_job='/actions/jobs/'+JOB_ID
            identity=dict(id=1416489937,full_name='haji84/RACE-AI')
            run_data=dict(id=int(RUN_ID),url=API+api_run,head_branch='main',path=reader._PRODUCER_WORKFLOW,event='schedule',
                          status='completed',conclusion='success',head_sha=revision,run_attempt=1,repository=identity,head_repository=identity)
            job=dict(id=int(JOB_ID),run_id=int(RUN_ID),run_attempt=1,name=reader._PRODUCER_JOB,head_sha=revision,url=API+api_job,
                     started_at=zulu(first-timedelta(seconds=5)),completed_at=zulu(logged+timedelta(seconds=8)),
                     status='completed',conclusion='success')
            client=Mock()
            client.json.side_effect={api_run+'/attempts/1':run_data,
                api_run+'/jobs?per_page=100&filter=all':dict(total_count=1,jobs=[job])}.__getitem__
            client.job_log.return_value=(zulu(logged)+' '+logged_value.getvalue()).encode()
            scored=reader.evaluate(database,client,RUN_ID+'@1',DAY,pem,recipient,now=lambda:datetime.now(timezone.utc),
                                    load_results=results_reader)
            assert scored['readback_forecasts']==7 and scored['metrics']['common_scorable']==6
        return dict(schema='DT_R1_NOTE_SETTLER_REHEARSAL_V1',actual_pre_race_card_bytes=7,result=scored,
                    capture_manifest_sha256=sha256(receipt_manifest).hexdigest(),
                    test_recipients_and_synthetic_actions_metadata=True,local_bare_git_only=True,
                    production_private_key_used=False,elapsed_seconds=round(monotonic()-started,3))


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,required=True)
    parser.add_argument('--source',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(run(args.repo,args.source),sort_keys=True,indent=2))
