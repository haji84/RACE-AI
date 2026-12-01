"""Synthetic source-free tests for the same-card price audit."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.policy import clock
from scripts import keirin_dt_r1_note_quote_audit as audit


class NoteQuoteAuditTests(unittest.TestCase):
    def setUp(self):
        day = audit.DAY
        self.raw = b'synthetic cipher'
        self.now = lambda: clock(f'{day}T20:00:00+09:00')
        self.originals, self.rows, self.pins = {}, [], {}
        for n in range(1, 5):
            rid = f'2026120175{n:02d}'
            url = f'https://keirin.kdreams.jp/matsuyama/racedetail/75202612010100{n:02d}/'
            cars = [1, 2, 3, 4, 5]
            self.originals[rid] = dict(forecast={'starters': cars, 'trifectas': [{'cars': [1, 2, 3]}]},
                selection={'starter_cars': cars, 'tickets': [[1, 2, 3], [1, 2, 4]]}, evidence=dict(
                    source_sha256='a' * 64, source_url=url, observed_at=f'{day}T06:10:00+09:00',
                    calculated_at=f'{day}T06:20:00+09:00', published_cutoff_at=f'{day}T10:00:00+09:00'))
            if n < 4:
                self.rows.append(dict(race_id=rid, source_url=url, source_at=f'{day}T06:05:00+09:00',
                                      observed_at=f'{day}T06:10:00+09:00',
                                      quotes={'1-2-3': 43.7, **({'1-2-4': 99.7} if n == 2 else {})}))
                self.pins[rid] = dict(bytes_sha256='a' * 64, starter_cars=cars)
        self.proof = SimpleNamespace(receipt=dict(day_jst=day, producer_run_id=audit.RUN_ID, producer_run_attempt=1,
            forecasts_frozen_at=audit.FORECAST_FROZEN_AT, archive_commit=audit.FORECAST_ARCHIVE_COMMIT,
            new_forecasts=4), started=clock(f'{day}T06:00:00+09:00'), logged=clock(audit.FORECAST_FROZEN_AT))
        self.header = dict(day_jst=day, observed_at=audit.QUOTE_SEALED_AT)

    def run_audit(self, *, valid_sha=True, valid_count=3):
        book = dict(schema=audit.odds.SCHEMA, day=audit.DAY, published_at=audit.QUOTE_SEALED_AT, races=self.rows)
        packet = dict(schema=audit.market.SCHEMA, day_jst=audit.DAY, book=book, source_pins=self.pins,
                      safe_report={'day_jst': audit.DAY, 'source_races': valid_count})
        reader = Mock(return_value=packet)
        pinned_sha = sha256(self.raw).hexdigest() if valid_sha else '0' * 64
        with (patch.object(audit, 'FORECAST_RACES', 4), patch.object(audit, 'QUOTE_RACES', 3),
              patch.object(audit, 'QUOTE_CIPHER_SHA256', pinned_sha),
              patch.object(audit.git, 'read_blob_bytes', return_value=self.raw) as read,
              patch.object(audit.codec, '_checked_cipher', return_value=self.header),
              patch.object(audit.codec, 'verified_evidence_reader', return_value=reader)):
            if not valid_sha:
                with self.assertRaisesRegex(ValueError, 'NOTE_QUOTE_AUDIT_CIPHER_SHA'):
                    audit.audit('work', self.proof, self.originals, b'fixture', now=self.now)
                reader.assert_not_called()
                return None
            report = audit.audit('work', self.proof, self.originals, b'fixture', now=self.now)
            read.assert_called_once_with('work', audit.QUOTE_ARCHIVE_COMMIT, audit.QUOTE_PATH,
                                         max_bytes=audit.MAX_QUOTE_BYTES)
            return report

    def test_same_card_coverage_distinguishes_before_forecast_from_before_seal(self):
        self.pins[self.rows[2]['race_id']]['bytes_sha256'] = 'b' * 64
        result = self.run_audit()
        self.assertEqual(result['registered_forecasts'], 4)
        self.assertEqual(result['quote_archive_races'], 3)
        self.assertEqual(result['source_matched_pre_calculation_races'], 2)
        self.assertEqual(result['source_matched_sealed_before_calculation_races'], 0)
        self.assertEqual(result['fixed_one']['races_with_quote'], 2)
        self.assertEqual(result['adaptive']['races_with_all_quotes'], 1)
        self.assertEqual(result['adaptive']['quoted_tickets'], 3)
        self.assertEqual(result['adaptive']['selected_tickets'], 8)
        self.assertEqual(result['holds'], {'SOURCE_SHA_MISMATCH': 1, 'QUOTE_CARD_ABSENT': 1})
        raw = json.dumps(result)
        for forbidden in ('43.7', '99.7', '1-2-3', '202612017501', 'source_url'):
            self.assertNotIn(forbidden, raw)

    def test_late_mismatched_observation_and_starters_hold(self):
        first, second, third = self.rows
        self.originals[first['race_id']]['evidence']['calculated_at'] = f'{audit.DAY}T06:09:00+09:00'
        second['observed_at'] = f'{audit.DAY}T06:11:00+09:00'
        self.pins[third['race_id']]['starter_cars'] = [1, 2, 3, 4, 6]
        result = self.run_audit()
        self.assertEqual(result['fixed_one']['races_with_quote'], 0)
        self.assertEqual(result['holds'], {'QUOTE_NOT_PRE_CALCULATION': 1, 'OBSERVATION_MISMATCH': 1,
                                         'STARTERS_MISMATCH': 1, 'QUOTE_CARD_ABSENT': 1})

    def test_mismatched_bounded_blobs_and_receipts_are_rejected(self):
        self.run_audit(valid_sha=False)
        with self.assertRaisesRegex(ValueError, 'NOTE_QUOTE_AUDIT_BOOK_SCOPE'):
            self.run_audit(valid_count=2)
        saved = deepcopy(self.header)
        self.header['observed_at'] = audit.FORECAST_FROZEN_AT
        with self.assertRaisesRegex(ValueError, 'NOTE_QUOTE_AUDIT_ENVELOPE'):
            self.run_audit()
        self.header = saved
        self.proof.receipt['producer_run_id'] = '9999'
        with patch.object(audit.git, 'read_blob_bytes') as read:
            with self.assertRaisesRegex(ValueError, 'NOTE_QUOTE_AUDIT_ORIGINAL_SCOPE'):
                audit.audit('work', self.proof, self.originals, b'fixture', now=self.now)
        read.assert_not_called()
