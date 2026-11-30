from contextlib import redirect_stdout
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from race_ai.keirin_note_view import attach_archive, canonical, import_site
from research.chatgpt_dt_r1.public_shortlists import MODEL_SHA
from tests.test_keirin_dt_r1_public_card_replay import KDREAMS_CUTOFF, receipt, source_page
from scripts import keirin_dt_r1_note_forecast as forecast
from scripts.keirin_capture_public_two_sources import SCHEMA as CAPTURE_SCHEMA
from scripts.keirin_note_feed_cycle import source_archive
from scripts.keirin_publish_secondary_context import INPUT_COLLECTION_SCHEMA
from tests.test_keirin_result_unread_racecard import KDREAMS_URL, NETKEIRIN_URL, RACE_ID, netkeirin_card


DAY = '2030-01-15'
IMPORTED_AT = DAY + 'T16:05:00+09:00'
FROZEN_AT = datetime.fromisoformat(DAY + 'T21:00:00+09:00')
REPO = Path(__file__).resolve().parents[1]


def net_lineup(groups, **kwargs):
    tokens = [car for i, group in enumerate(groups) for car in ([None] if i else []) + list(group)]
    slots = ''.join('<div class="DeployInBox"><div class="Shaban_InBox">' +
                    (f'<span class="Waku{car} Shaban_Num">{car}</span>' if car else '<span class="WakuSeparat"></span>') +
                    '<span class="Name"></span></div></div>' for car in tokens)
    section = ('<section class="Contents_Box DeployYoso"><div class="DeployYosoIn">'
               '<span class="DeployTitle">並び予想</span><div class="DeployYosoWrap">'
               f'<div class="DeployBox Grid3">{slots}</div></div></div></section>')
    return netkeirin_card(**kwargs).replace(b'</body>', section.encode()+b'</body>')


def capture(root, *, stored=True, cutoff=KDREAMS_CUTOFF, kd=None, net=None, net_keep=True, net_fields=None):
    raw = source_page() if kd is None else kd
    observed = receipt(raw)
    receipts = [observed]
    if net is not None:
        net_receipt = dict(receipt(net), url=NETKEIRIN_URL)
        net_receipt.update(net_fields or {})
        receipts.append(net_receipt)
    day = root/'data'/DAY
    day.mkdir(parents=True)
    (root/'raw').mkdir()
    manifest = dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,source_receipts=receipts,daily_coverage={},
        source_manifest=dict(schema=CAPTURE_SCHEMA,day_jst=DAY,source_use_scope='OWNER_PERSONAL_RESEARCH_ONLY',
            races=[dict(race_id=RACE_ID,kdreams_url=KDREAMS_URL,netkeirin_url=NETKEIRIN_URL,cutoff_hint=cutoff)]),
        safe_report=dict(schema=INPUT_COLLECTION_SCHEMA,day_jst=DAY,provider_denied=False,
                         captured_race_ids=[],priority_window_race_ids=[]))
    (day/'manifest.json').write_bytes(canonical(manifest))
    (day/'reference_AB.json').write_bytes(b'[]')
    html = root/'raw'/f"{observed['bytes_sha256']}.html"
    if stored:
        html.write_bytes(raw)
    if net is not None and net_keep:
        (root/'raw'/f'{sha256(net).hexdigest()}.html').write_bytes(net)
    note = import_site(root,source_commit='b'*40,clock=lambda:datetime.fromisoformat(IMPORTED_AT))
    note.update(scope='OWNER_MATCHED_SOURCE_RESEARCH_REFRESH',source_site=None,
                source_profile='owner-imported-kdreams-netkeirin-20261120',actual_four_model_forecast_saved=False)
    note = attach_archive(note,'source-inputs.tar.gz',source_archive(root))
    if not stored:
        html.write_bytes(raw)
    if net is not None and not net_keep:
        (root/'raw'/f'{sha256(net).hexdigest()}.html').write_bytes(net)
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


class NetkeirinAuditTests(unittest.TestCase):
    def audit(self, **kwargs):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            note, entry = capture(root, **kwargs)
            return forecast.audit_saved_netkeirin(root, note, entry, source_note_commit='a'*40)

    def test_offline_cli_uses_the_verified_note_context_and_emits_only_aggregate(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            note, entry = capture(root, kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 5]]))
            note_path, entry_path = root/'verified-note.json', root/'verified-entry.json'
            note_path.write_bytes(canonical(note))
            entry_path.write_bytes(canonical(entry))
            argv = ['audit', '--private-root', str(root), '--verified-note', str(note_path),
                    '--verified-entry', str(entry_path), '--source-note-commit', 'a'*40]
            with patch('sys.argv', argv), redirect_stdout(StringIO()) as stream:
                self.assertEqual(forecast.main(), 0)
            report = json.loads(stream.getvalue())
            self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 1)
            self.assertNotIn(NETKEIRIN_URL, stream.getvalue())
            self.assertNotIn('tickets', stream.getvalue())

    def test_accepts_safe_missing_line_count_without_running_forecast(self):
        with (patch.object(forecast, 'PublicCardReplay') as model,
              patch.object(forecast.archive, 'retain') as store):
            report = self.audit(kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 5]]))
        self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 1)
        self.assertEqual(report['verified_pairs'], 1)
        self.assertEqual(report['source_note_trust'], 'CALLER_VERIFIED')
        self.assertEqual(report['provider_requests'], 0)
        self.assertEqual(report['result_reads'], 0)
        self.assertFalse(any(key in str(report) for key in (RACE_ID, '例示選手', 'starter_cars', 'tickets')))
        model.assert_not_called()
        store.assert_not_called()

    def test_rejects_incomplete_duplicate_wrong_identity_and_conflicting_line(self):
        for options in (dict(kd=source_page(formation=()), net=net_lineup([[1], [2, 3, 4]])),
                        dict(kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 4]])),
                        dict(kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 5]], conflicting_name=4)),
                        dict(kd=source_page(), net=net_lineup([[1, 3], [2, 4, 5]]))):
            with self.subTest():
                self.assertEqual(self.audit(**options)['netkeirin_eligible_missing_kdreams_races'], 0)

    def test_excludes_girls_contested_and_hidden_lineup(self):
        net = net_lineup([[1, 2], [3, 4, 5]])
        girls = self.audit(kd=source_page(class_label='ガールズ予選', formation=()), net=net)
        contested = self.audit(kd=source_page(formation=('bracket_open', 1, 2, 'bracket_close', 3, 4, 5)), net=net)
        hidden = self.audit(kd=source_page(formation=()),
            net=net.replace(b'<span class="Waku1 Shaban_Num">', b'<span hidden class="Waku1 Shaban_Num">'))
        self.assertEqual(girls['girls_excluded_races'], 1)
        self.assertEqual(contested['kdreams_contested_races'], 1)
        self.assertEqual(hidden['line_held_races'], 1)
        for report in (girls, contested, hidden):
            self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 0)

    def test_known_agreement_and_canonical_mismatch_have_separate_counts(self):
        raw = net_lineup([[1, 2], [3, 4, 5]])
        report = self.audit(kd=source_page(), net=raw)
        self.assertEqual(report['matching_existing_line_races'], 1)
        self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 0)
        other = (RACE_ID[:-2] + '02').encode()
        report = self.audit(kd=source_page(formation=()), net=raw.replace(RACE_ID.encode(), other, 1))
        self.assertEqual(report['line_held_races'], 1)
        self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 0)

    def test_rejects_invalid_receipt_and_unarchived_bytes(self):
        for fields in (dict(status=200.0), dict(bytes=1), dict(captured_at=KDREAMS_CUTOFF),
                       dict(captured_at='2030-01-14T16:00:00+09:00')):
            with self.subTest(fields=fields):
                report = self.audit(kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 5]]),
                                    net_fields=fields)
                self.assertEqual(report['netkeirin_eligible_missing_kdreams_races'], 0)
                self.assertEqual(report['source_held_races'], 1)
        with self.assertRaisesRegex(ValueError, 'SECONDARY_DOSSIER_ARCHIVE_SOURCE_MISSING'):
            self.audit(kd=source_page(formation=()), net=net_lineup([[1, 2], [3, 4, 5]]), net_keep=False)
