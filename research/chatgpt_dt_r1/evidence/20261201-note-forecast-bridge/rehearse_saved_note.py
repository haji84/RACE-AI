"""Rehearse the same-run Note-to-DT-R1 bridge locally with saved racecard bytes."""
from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from subprocess import DEVNULL, check_output
from tempfile import TemporaryDirectory
from time import monotonic

from race_ai import keirin_dt_r1_note_archive as archive, keirin_note_feed as feed
from race_ai import keirin_official_run_history as codec, keirin_public_forecasts as public
from race_ai.keirin_note_view import attach_archive, canonical, import_site
from research.chatgpt_dt_r1.public_card_replay import card_from_kdreams
from scripts.keirin_capture_public_two_sources import SCHEMA as CAPTURE_SCHEMA
from scripts.keirin_dt_r1_note_forecast import freeze_note_forecasts
from scripts.keirin_note_feed_cycle import source_archive
from scripts.keirin_publish_result_unread import _source
from scripts.keirin_publish_secondary_context import INPUT_COLLECTION_SCHEMA

DAY = '2026-11-28'


class LocalNoteStore(feed.NoteFeedGit):
    def _remote(self):
        return 'origin'


class LocalForecastStore(public.PublicForecastGit):
    def _remote(self):
        return 'origin'


def rehearse(repo, saved_capture):
    start = monotonic()
    with TemporaryDirectory(prefix='dt-r1-rehearse-saved-note-') as folder:
        root = Path(folder)
        database, remote, private = (root/'git', root/'remote.git', root/'capture')
        private.mkdir(mode=0o700)
        check_output(['git','init','--bare',str(remote)],stderr=DEVNULL)
        check_output(['git','init',str(database)],stderr=DEVNULL)
        check_output(['git','-C',str(database),'remote','add','origin',str(remote)])
        site_store, forecast_store = LocalNoteStore(database), LocalForecastStore(database)
        seed = f'references/{DAY}.json'
        baseline = forecast_store.commit({seed:b'unchanged\n'},None)
        forecast_store.push(baseline,None)

        retained = json.loads((saved_capture/'cards-observed.json').read_bytes())
        cases, source_receipts = [], []
        (private/'raw').mkdir(mode=0o700)
        for observed in retained:
            case, receipt = observed['race_id'], observed['kdreams_receipt']
            raw, url = _source(saved_capture,receipt,generated_at=datetime.now(timezone.utc))
            entry = card_from_kdreams(case,raw,receipt)
            (private/'raw'/f"{receipt['bytes_sha256']}.html").write_bytes(raw)
            cases.append(dict(race_id=case,kdreams_url=url,
                netkeirin_url='https://keirin.netkeiba.com/race/entry/?race_id='+case,cutoff_hint=entry['published_cutoff_at']))
            source_receipts.append(receipt)
        manifest = dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,source_receipts=source_receipts,daily_coverage={},
            source_manifest=dict(schema=CAPTURE_SCHEMA,day_jst=DAY,source_use_scope='OWNER_PERSONAL_RESEARCH_ONLY',races=cases),
            safe_report=dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,provider_denied=False,
                captured_race_ids=[],priority_window_race_ids=[]))
        dated = private/'data'/DAY
        dated.mkdir(parents=True)
        (dated/'manifest.json').write_bytes(canonical(manifest))
        (dated/'reference_AB.json').write_bytes(b'[]')
        revision = check_output(['git','-C',str(repo),'rev-parse','HEAD'],text=True).strip()
        note = import_site(private,source_commit=revision)
        note.update(scope='OWNER_MATCHED_SOURCE_RESEARCH_REFRESH',source_site=None,
                    source_profile='owner-imported-kdreams-netkeirin-20261120',actual_four_model_forecast_saved=False)
        note = attach_archive(note,'source-inputs.tar.gz',source_archive(private))
        recipient = feed.create_recipient(root/'test-note-recipient')['public']
        snapshot = feed.seal_snapshot(note,recipient,kind='research')
        note_receipt = feed.publish_snapshot(site_store,recipient,snapshot,expected_parent=None)
        note_commit = note_receipt['source_commit']
        assert sha256(site_store.read(note_commit,'views/'+snapshot['entry']['cipher_sha256']+'.json')).hexdigest() == snapshot['entry']['cipher_sha256']
        end_archive = monotonic()
        first = freeze_note_forecasts(repo,private,note,snapshot['entry'],source_note_commit=note_commit,store=forecast_store)
        first_seconds = monotonic()-end_archive
        head = first['archive_commit']
        slot_prefix = f'dt-r1-note-origins/{DAY}/'
        expected = {row['race_id'] for row in cases}
        assert first['new_forecasts'] == len(expected) == 7
        assert archive.saved_ids(forecast_store,day=DAY) == expected
        cipher_bytes, total_cipher_bytes = {}, 0
        for rid in sorted(expected):
            raw = forecast_store.read_previous(head,slot_prefix+rid+'.sealed.json')
            assert not any(field in raw for field in (b'probability',b'tickets',b'keirin.kdreams.jp'))
            assert codec._checked_cipher(raw)['owner_RSA_SPKI_sha256'] == codec.storage.PINNED_OWNER_SPKI_SHA256
            cipher_bytes[rid] = sha256(raw).hexdigest()
            total_cipher_bytes += len(raw)
        second = freeze_note_forecasts(repo,private,note,snapshot['entry'],source_note_commit=note_commit,store=forecast_store)
        assert second['new_forecasts'] == 0 and second['already_retained'] == 7 and forecast_store.head() == head
        assert forecast_store.read_previous(head,seed) == b'unchanged\n'
        return dict(schema='DT_R1_NOTE_FORECAST_LOCAL_REHEARSAL_V1',day_jst=DAY,code_commit=revision,
            validated_cards=len(retained),first_receipt=first,repeat_receipt=second,unchanged_prior_state=True,
            saved_ciphertexts=len(cipher_bytes),total_ciphertext_bytes=total_cipher_bytes,
            owner_rsa_public_fingerprint=codec.storage.PINNED_OWNER_SPKI_SHA256,production_key_used_for_decryption=False,
            source_manifest_cutoffs_recreated_from_same_saved_details=True,local_bare_git_only=True,
            provider_requests=0,target_result_reads=0,official_prospective_races=0,
            capture_to_cipher_seconds=round(first_seconds,3),elapsed_seconds=round(monotonic()-start,3),
            verified_cipher_digest=sha256(canonical(cipher_bytes)).hexdigest())


if __name__ == '__main__':
    args = ArgumentParser(description=__doc__)
    args.add_argument('--repo',type=Path,required=True)
    args.add_argument('--source',type=Path,required=True)
    parsed = args.parse_args()
    print(json.dumps(rehearse(parsed.repo,parsed.source),sort_keys=True,indent=2))
