from contextlib import redirect_stdout
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from subprocess import DEVNULL, check_output
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai import keirin_dt_r1_note_archive as note_archive, keirin_note_feed as feed
from race_ai import keirin_official_run_history as codec
from race_ai.keirin_github_evidence_client import API
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from scripts import keirin_dt_r1_note_settle as settle
from scripts.keirin_dt_r1_note_forecast import freeze_note_forecasts
from scripts.keirin_note_feed_cycle import _emit_dt_r1_forecast_marker
from tests.test_keirin_dt_r1_note_archive import LocalStore
from tests.test_keirin_dt_r1_note_forecast import capture
from tests.test_keirin_dt_r1_public_card_replay import KDREAMS_CUTOFF, KDREAMS_REPLAYED, RACE_ID, receipt, source_page


DAY = '2030-01-15'
RUN_ID = '543'
JOB_ID = '544'
BEGUN = '2030-01-15T06:59:00Z'
FINISHED = '2030-01-15T12:02:00Z'
LOGGED = '2030-01-15T12:01:05.1234567Z'
FROZEN = '2030-01-15T12:00:20+00:00'
NOW = datetime.fromisoformat('2030-01-15T12:05:00+00:00')
REPO = Path(__file__).resolve().parents[1]
REPOSITORY = {'id':1416489937,'full_name':'haji84/RACE-AI'}


def claimed_receipt():
    return dict(schema='DT_R1_NOTE_FORECAST_RECEIPT_V1',day_jst=DAY,producer_run_id=RUN_ID,
        producer_run_attempt=1,producer_code_commit='a'*40,archive_commit='c'*40,source_note_commit='d'*40,
        source_note_cipher_sha256='e'*64,forecasts_frozen_at=FROZEN,observed_races=5,eligible_card_races=3,
        new_forecasts=1,already_retained=1,held_cards=1,provider_source_requests=0,target_result_reads_before_freeze=0)


def log_line(value, *, stamp=LOGGED):
    return f'{stamp} DT_R1_NOTE_FORECAST_RECEIPT {json.dumps(value)}\n'.encode()


def github(*, value=None, run_updates=None, job_updates=None, raw_log=None):
    base = '/actions/runs/'+RUN_ID
    run = dict(id=int(RUN_ID),url=API+base,head_branch='main',event='schedule',status='completed',conclusion='success',
               path='.github/workflows/keirin-pr71-owner-autonomous.yml',head_sha='a'*40,run_attempt=1,
               repository=REPOSITORY,head_repository=REPOSITORY)
    run.update(run_updates or {})
    job = dict(id=int(JOB_ID),run_id=int(RUN_ID),run_attempt=1,name='github-hosted-pr71-cycle',
               status='completed',conclusion='success',head_sha=run['head_sha'],url=API+'/actions/jobs/'+JOB_ID,
               started_at=BEGUN,completed_at=FINISHED)
    job.update(job_updates or {})
    client = Mock()
    client.json.side_effect = {base:run,base+'/jobs?per_page=100&filter=all':dict(total_count=1,jobs=[job])}.__getitem__
    client.job_log.return_value = raw_log if raw_log is not None else log_line(value or claimed_receipt())
    return client


class NoteSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw=source_page()
        cls.original=dict(PublicCardReplay(REPO).predict(card_from_kdreams(RACE_ID,raw,receipt(raw)),
            calculated_at=KDREAMS_REPLAYED),source_note_commit='d'*40,source_note_cipher_sha256='e'*64)

    def test_only_completed_canonical_run_may_supply_the_receipt(self):
        for run,job in (({'head_branch':'other'},None),({'event':'pull_request'},None),
                        ({'conclusion':'cancelled'},None),(None,{'run_attempt':2}),(None,{'conclusion':'failure'})):
            client=github(run_updates=run,job_updates=job)
            with self.subTest(run=run,job=job),self.assertRaises(ValueError):
                settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
            client.job_log.assert_not_called()
        client=github()
        proof=settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
        self.assertEqual(proof.receipt,claimed_receipt())
        client.job_log.assert_called_once_with(JOB_ID)

    def test_exact_successful_attempt_remains_readable_after_no_addition_rerun(self):
        client=github()
        base='/actions/runs/'+RUN_ID
        first=client.json(base)
        jobs=client.json(base+'/jobs?per_page=100&filter=all')['jobs']
        latest_job=dict(jobs[0],id=545,run_attempt=2,url=API+'/actions/jobs/545')
        client.json.side_effect={base:dict(first,run_attempt=2),base+'/attempts/1':first,
                                 base+'/jobs?per_page=100&filter=all':dict(total_count=2,jobs=jobs+[latest_job])}.__getitem__
        client.job_log.side_effect={JOB_ID:log_line(claimed_receipt()),'545':b'rerun kept earlier originals'}.__getitem__
        with self.assertRaisesRegex(ValueError,'PRODUCER_LOG_RECEIPT_MISSING_OR_AMBIGUOUS'):
            settle.inspect_producer(client,RUN_ID,DAY,now=NOW)
        client.job_log.reset_mock()
        proof=settle.inspect_producer(client,RUN_ID+'@1',DAY,now=NOW)
        self.assertEqual(proof.receipt['producer_run_attempt'],1)
        client.job_log.assert_called_once_with(JOB_ID)

    def test_duplicate_unsafe_or_postjob_receipt_is_rejected(self):
        records=[log_line(claimed_receipt())*2,b'no marker',
                 log_line(dict(claimed_receipt(),new_forecasts=3)),
                 log_line(dict(claimed_receipt(),tickets='not public')),
                 log_line(claimed_receipt(),stamp='2030-01-15T12:03:00Z')]
        for data in records:
            with self.subTest(data=data[:45]),self.assertRaises(ValueError):
                settle.inspect_producer(github(raw_log=data),RUN_ID,DAY,now=NOW)

    def test_protected_readback_does_not_open_any_result_when_one_origin_fails(self):
        load_results=Mock()
        with patch.object(settle,'read_originals',side_effect=ValueError('wrong source')):
            with self.assertRaises(ValueError):
                settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW,load_results=load_results)
        load_results.assert_not_called()

    def test_readback_only_and_score_stage_are_separate(self):
        events=[]
        def restored(*args,**kwargs):
            events.append('origins')
            return {RACE_ID:self.original},dict(origin_cipher_set_sha256='f'*64)
        def result_loader():
            events.append('results')
            return '7'*40,{'results':(None,None),'rosters':(None,None)}
        with patch.object(settle,'read_originals',side_effect=restored):
            response=settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW)
            self.assertEqual(events,['origins'])
            self.assertEqual(response['state'],'DT_R1_NOTE_ORIGINALS_READBACK_VERIFIED')
            self.assertFalse(response['result_snapshot_read'])
            response=settle.evaluate(None,github(),RUN_ID,DAY,None,None,now=lambda:NOW,load_results=result_loader)
        self.assertEqual(events,['origins','origins','results'])
        self.assertEqual(response['readback_forecasts'],1)
        self.assertEqual(response['site_observed_races'],5)
        self.assertNotIn('registered_races',response)
        self.assertTrue(response['result_snapshot_read'])
        self.assertEqual(response['metrics']['common_scorable'],0)


class SavedNoteRoundTripTests(unittest.TestCase):
    def test_exact_git_origin_and_source_note_are_read_before_result_stage(self):
        with TemporaryDirectory() as folder:
            root=Path(folder)
            database,remote,source=(root/'reader',root/'remote.git',root/'source')
            source.mkdir(mode=0o700)
            check_output(['git','init','--bare',str(remote)],stderr=DEVNULL)
            check_output(['git','init',str(database)],stderr=DEVNULL)
            check_output(['git','remote','add','origin',str(remote)],cwd=database)
            store=LocalStore(database)
            seed=f'references/{DAY}.json'
            base=store.commit({seed:b'untouched'},None)
            store.push(base,None)
            recipient=feed.create_recipient(root/'owner-note')['public']
            note,_=capture(source)
            published_time=datetime.fromisoformat(DAY+'T16:06:00+09:00')
            created=feed.seal_snapshot(note,recipient,kind='research',clock=lambda:published_time)
            key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
            pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
            pin=sha256(key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
            private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
            model_key=root/'owner.pub'
            model_key.write_bytes(pub)
            with (patch.object(feed.NoteFeedGit,'_remote',return_value='origin'),
                  patch.object(codec.storage,'PINNED_OWNER_SPKI_SHA256',pin),
                  patch('scripts.keirin_dt_r1_note_forecast.OWNER_PUBLIC_KEY',str(model_key))):
                note_store=feed.NoteFeedGit(database)
                published=feed.publish_snapshot(note_store,recipient,created,expected_parent=None)
                note_commit=published['source_commit']
                clocks=iter((datetime.fromisoformat(KDREAMS_REPLAYED),datetime.fromisoformat(FROZEN)))
                frozen=freeze_note_forecasts(REPO,source,note,created['entry'],source_note_commit=note_commit,
                                             clock=lambda:next(clocks),store=store)
                self.assertEqual(frozen['new_forecasts'],1)
                receipt_text=StringIO()
                with redirect_stdout(receipt_text):
                    _emit_dt_r1_forecast_marker(day=DAY,source_commit='a'*40,source_note_commit=note_commit,
                        source_note_cipher_sha256=created['entry']['cipher_sha256'],observed_races=1,
                        forecast=frozen,run_id=RUN_ID,run_attempt='1')
                producer_log=(LOGGED+' '+receipt_text.getvalue()).encode()
                advanced=store.commit({seed:b'new unrelated projection'},store.head())
                store.push(advanced,store.head())
                positive=settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,now=lambda:NOW)
                self.assertEqual(positive['readback_forecasts'],1)
                self.assertEqual(positive['archive_commit'],frozen['archive_commit'])
                self.assertEqual(len(positive['origin_cipher_set_sha256']),64)
                self.assertNotIn('probability',str(positive))
                observed=DAY+'T20:55:00+09:00'
                kdreams_url=receipt(source_page())['url']
                result=dict(schema='KEIRIN_PUBLISHED_RESULTS_V1',date=DAY,checked_at=observed,races=[
                    dict(race_id=RACE_ID,state='matched',comparison=dict(race_id=RACE_ID,
                        authority='cross_source_reference',comparison_scope='POST_CUTOFF_REFERENCE',
                        observed_at=observed,winning_3t=[1,2,3],winning_2t=[1,2],payouts_100yen={'2t':200,'3t':600},
                        sources=[dict(source_id='kdreams',checked_at=observed,url=kdreams_url+'?pageType=result'),
                                 dict(source_id='netkeirin',checked_at=observed,
                                      url='https://keirin.netkeiba.com/race/result/?race_id='+RACE_ID)]))])
                roster=dict(schema='KEIRIN_PUBLIC_RESULT_ROSTER_V1',date=DAY,generated_at=published_time.isoformat(),
                    forecast_asset_sha256='5'*64,races=[dict(race_id=RACE_ID,date=DAY,venue='架空会場',race_no=3,
                        published_cutoff_at=KDREAMS_CUTOFF,source_url=kdreams_url,
                        observed_riders=[dict(number=car) for car in range(1,6)])])
                result_loader=Mock(return_value=('7'*40,{'results':('8'*64,result),'rosters':('9'*64,roster)}))
                scored=settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,
                                       now=lambda:NOW,load_results=result_loader)
                self.assertEqual(scored['state'],'DT_R1_NOTE_ORIGINALS_SCORED')
                self.assertEqual(scored['metrics']['common_scorable'],1)
                self.assertEqual(scored['metrics_scope'],'THIS_PRODUCER_FORECASTS')
                self.assertFalse(scored['metrics']['official_result_authenticated'])
                result_loader.assert_called_once()
                origin_path=note_archive._path(DAY,RACE_ID)
                bad=store.commit({origin_path:b'changed ciphertext'},store.head())
                store.push(bad,store.head())
                result_loader=Mock()
                with self.assertRaisesRegex(ValueError,'ARCHIVE_ORIGINAL_CHANGED'):
                    settle.evaluate(database,github(raw_log=producer_log),RUN_ID,DAY,private,recipient,
                                    now=lambda:NOW,load_results=result_loader)
                result_loader.assert_not_called()
