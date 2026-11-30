from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from race_ai.keirin_note_view import attach_archive, canonical, import_site
from research.chatgpt_dt_r1.public_card_replay import PublicCardReplay, card_from_kdreams
from research.chatgpt_dt_r1.public_shortlists import MODEL_SHA
from tests.test_keirin_dt_r1_public_card_replay import KDREAMS_CUTOFF, receipt, source_page
from scripts import keirin_dt_r1_note_forecast as forecast
from scripts.keirin_capture_public_two_sources import SCHEMA as CAPTURE_SCHEMA
from scripts.keirin_note_feed_cycle import source_archive
from scripts.keirin_publish_secondary_context import INPUT_COLLECTION_SCHEMA
from tests.test_keirin_result_unread_racecard import KDREAMS_URL, NETKEIRIN_URL, RACE_ID


DAY = '2030-01-15'
IMPORTED_AT = DAY + 'T16:05:00+09:00'
FROZEN_AT = datetime.fromisoformat(DAY + 'T21:00:00+09:00')
REPO = Path(__file__).resolve().parents[1]


def capture(root, *, stored=True, cutoff=KDREAMS_CUTOFF, raw=None):
    raw = source_page() if raw is None else raw
    observed = receipt(raw)
    day = root/'data'/DAY
    day.mkdir(parents=True)
    (root/'raw').mkdir()
    manifest = dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,source_receipts=[observed],daily_coverage={},
        source_manifest=dict(schema=CAPTURE_SCHEMA,day_jst=DAY,source_use_scope='OWNER_PERSONAL_RESEARCH_ONLY',
            races=[dict(race_id=RACE_ID,kdreams_url=KDREAMS_URL,netkeirin_url=NETKEIRIN_URL,cutoff_hint=cutoff)]),
        safe_report=dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,provider_denied=False,
                         captured_race_ids=[],priority_window_race_ids=[]))
    (day/'manifest.json').write_bytes(canonical(manifest))
    (day/'reference_AB.json').write_bytes(b'[]')
    html = root/'raw'/f"{observed['bytes_sha256']}.html"
    if stored:
        html.write_bytes(raw)
    note = import_site(root,source_commit='b'*40,clock=lambda:datetime.fromisoformat(IMPORTED_AT))
    note.update(scope='OWNER_MATCHED_SOURCE_RESEARCH_REFRESH',source_site=None,
                source_profile='owner-imported-kdreams-netkeirin-20261120',actual_four_model_forecast_saved=False)
    note = attach_archive(note,'source-inputs.tar.gz',source_archive(root))
    if not stored:
        html.write_bytes(raw)
    entry = dict(kind='research',days=[DAY],source_content_sha256=sha256(canonical(note)).hexdigest(),
                 cipher_sha256='c'*64,created_at=IMPORTED_AT,captured_race_ids=[],priority_window_race_ids=[])
    return note,entry


class NoteForecastTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o700)
        self.store = Mock()

    def freeze(self,note,entry):
        return forecast.freeze_note_forecasts(REPO,self.root,note,entry,source_note_commit='a'*40,
                                             clock=lambda:FROZEN_AT,store=self.store)

    def test_site_raw_only_uses_own_frozen_model_with_archived_receipts(self):
        note,entry = capture(self.root)
        with patch.object(forecast.archive,'saved_ids',return_value=set()), \
             patch.object(forecast.archive,'retain',return_value=dict(state='DT_R1_NOTE_ARCHIVE_SAVED',
                 archive_commit='d'*40,new_forecasts=1,already_retained=0)) as persist:
            report = self.freeze(note,entry)
        self.assertEqual(report,dict(state='DT_R1_NOTE_ARCHIVE_SAVED',provider_requests=0,
            archive_commit='d'*40,eligible_card_races=1,new_forecasts=1,already_retained=0,held_cards=0,
            forecasts_frozen_at=FROZEN_AT.isoformat()))
        self.assertEqual(persist.call_args.kwargs['frozen_at'],FROZEN_AT)
        record = persist.call_args.kwargs['records'][RACE_ID]
        self.assertEqual(record['forecast']['model_sha256'],MODEL_SHA)
        self.assertEqual(record['forecast']['cohort'],'retrospective')
        self.assertEqual(record['source_note_commit'],'a'*40)
        self.assertEqual(record['source_note_cipher_sha256'],entry['cipher_sha256'])
        self.assertEqual(record['evidence']['registered_riders'],0)
        self.assertNotIn('source_body',record)

    def test_timely_origin_keeps_exact_card_and_name_hashes_without_changing_forecast(self):
        note,entry = capture(self.root)
        started = datetime.fromisoformat(DAY+'T16:06:00+09:00')
        frozen = datetime.fromisoformat(DAY+'T20:00:00+09:00')
        raw = source_page()
        card = card_from_kdreams(RACE_ID, raw, receipt(raw))
        timing = iter((started, frozen))
        with patch.object(forecast.archive, 'saved_ids', return_value=set()), \
             patch.object(forecast.archive, 'retain', return_value=dict(new_forecasts=1, already_retained=0)) as persist:
            forecast.freeze_note_forecasts(REPO, self.root, note, entry, source_note_commit='a'*40,
                                           clock=lambda: next(timing), store=self.store)
        record = persist.call_args.kwargs['records'][RACE_ID]
        replay = PublicCardReplay(REPO).predict(card, calculated_at=started.isoformat())
        self.assertEqual({key: record[key] for key in replay}, replay)
        saved = record['starter_input']
        self.assertEqual(saved['card'], card)
        self.assertEqual(saved['name_sha256_by_car'],
                         {str(car): sha256(f'例示選手{car}'.encode()).hexdigest() for car in range(1, 6)})
        self.assertNotIn('例示選手', str(saved))
        self.assertNotIn('registration', str(saved))

    def test_origin_after_margin_has_no_capsule_even_if_calculation_started_early(self):
        note,entry = capture(self.root)
        timing = iter((datetime.fromisoformat(DAY+'T16:06:00+09:00'),
                       datetime.fromisoformat(DAY+'T20:00:01+09:00')))
        with patch.object(forecast.archive, 'saved_ids', return_value=set()), \
             patch.object(forecast.archive, 'retain', return_value=dict(new_forecasts=1, already_retained=0)) as persist:
            forecast.freeze_note_forecasts(REPO, self.root, note, entry, source_note_commit='a'*40,
                                           clock=lambda: next(timing), store=self.store)
        self.assertNotIn('starter_input', persist.call_args.kwargs['records'][RACE_ID])

    def test_verified_contest_adds_only_private_comparison_at_timely_freeze(self):
        raw = source_page(formation=(1,'bracket_open',(2,'競り'),(3,'競り'),'bracket_close','space',4,5))
        note, entry = capture(self.root, raw=raw)
        started = datetime.fromisoformat(DAY+'T16:06:00+09:00')
        ended = datetime.fromisoformat(DAY+'T20:00:00+09:00')
        timing = iter((started, ended))
        with patch.object(forecast.archive, 'saved_ids', return_value=set()), \
             patch.object(forecast.archive, 'retain', return_value=dict(new_forecasts=1, already_retained=0)) as persist:
            report = forecast.freeze_note_forecasts(REPO, self.root, note, entry, source_note_commit='a'*40,
                                                    clock=lambda: next(timing), store=self.store)
        original = persist.call_args.kwargs['records'][RACE_ID]
        self.assertIn('contest_comparison', original)
        direct = PublicCardReplay(REPO).predict(card_from_kdreams(RACE_ID,raw,receipt(raw)),
                                                calculated_at=started.isoformat())
        self.assertEqual(direct, {key: original[key] for key in direct})
        self.assertNotIn('contest_comparison', report)

    def test_verified_contest_loses_optional_comparison_when_batch_freezes_late(self):
        raw = source_page(formation=(1,'bracket_open',(2,'競り'),(3,'競り'),'bracket_close','space',4,5))
        note, entry = capture(self.root, raw=raw)
        timing = iter((datetime.fromisoformat(DAY+'T16:06:00+09:00'),
                       datetime.fromisoformat(DAY+'T20:00:01+09:00')))
        with patch.object(forecast.archive, 'saved_ids', return_value=set()), \
             patch.object(forecast.archive, 'retain', return_value=dict(new_forecasts=1, already_retained=0)) as persist:
            forecast.freeze_note_forecasts(REPO, self.root, note, entry, source_note_commit='a'*40,
                                           clock=lambda: next(timing), store=self.store)
        original = persist.call_args.kwargs['records'][RACE_ID]
        self.assertNotIn('contest_comparison', original)
        self.assertEqual(original['evidence']['line_status'], 'CONTESTED')

    def test_unsupported_contest_remains_an_ordinary_first_original(self):
        raw = source_page(formation=(1,4,'bracket_open',(2,'競り'),(3,'競り'),'bracket_close',5))
        note, entry = capture(self.root, raw=raw)
        at = datetime.fromisoformat(DAY+'T16:06:00+09:00')
        with patch.object(forecast.archive, 'saved_ids', return_value=set()), \
             patch.object(forecast.archive, 'retain', return_value=dict(new_forecasts=1, already_retained=0)) as persist:
            report = forecast.freeze_note_forecasts(REPO, self.root, note, entry, source_note_commit='a'*40,
                                                    clock=lambda: at, store=self.store)
        original = persist.call_args.kwargs['records'][RACE_ID]
        self.assertNotIn('contest_comparison', original)
        self.assertEqual(original['evidence']['line_status'], 'CONTESTED')
        self.assertEqual(report['held_cards'], 0)

    def test_existing_originals_are_skipped_before_loading_the_model(self):
        note,entry = capture(self.root)
        with patch.object(forecast.archive,'saved_ids',return_value={RACE_ID}), \
             patch.object(forecast,'PublicCardReplay') as replay,patch.object(forecast.archive,'retain') as persist:
            report = self.freeze(note,entry)
        self.assertEqual(report['already_retained'],1)
        self.assertEqual(report['new_forecasts'],0)
        replay.assert_not_called()
        persist.assert_not_called()

    def test_changed_note_or_missing_archived_member_is_rejected_before_persistence(self):
        note,entry = capture(self.root,stored=False)
        with patch.object(forecast.archive,'retain') as persist:
            with self.assertRaisesRegex(ValueError,'DT_R1_NOTE_ADMISSION'):
                self.freeze(dict(note,source_profile='bad'),entry)
            with self.assertRaisesRegex(ValueError,'SECONDARY_DOSSIER_ARCHIVE_SOURCE_MISSING'):
                self.freeze(note,entry)
        persist.assert_not_called()

    def test_conflicting_display_cutoff_is_held_before_creating_a_forecast(self):
        note,entry = capture(self.root,cutoff=DAY+'T20:16:00+09:00')
        with patch.object(forecast.archive,'saved_ids',return_value=set()),patch.object(forecast.archive,'retain') as persist:
            report = self.freeze(note,entry)
        self.assertEqual(report['held_cards'],1)
        self.assertEqual(report['new_forecasts'],0)
        persist.assert_not_called()
