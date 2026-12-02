"""Exercise the fixed, reviewed checkpoint evidence intake without remote data."""

from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical import checkpoint_annotations
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-12-03'
RACE = '202612038601'
ORIGINAL = 'a' * 64
RESULT = 'b' * 64
PLAN = 'c' * 64
AS_OF = datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc)
FROZEN = '2026-12-03T13:00:00+09:00'
CUT = '2026-12-03T11:14:00+09:00'
SOURCE_URL = 'https://keirin.jp/pc/dfw/portal/guest/report/GIII/86beppu/2026/report_1.html'
SOURCE_PATH = 'docs/evidence/gorical-611/dec3-beppu-prospective-checkpoint.observations.json'


class CheckpointAnnotationsTests(TestCase):
    def setUp(self):
        self.approved = set()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        self.file = self.repo / SOURCE_PATH
        self.file.parent.mkdir(parents=True)
        self.plan = {'day': DAY, 'plan_sha256': PLAN, 'phases': ['BELL', 'FINAL_HOME', 'GOAL'],
                     'cases': [{'race_id': RACE, 'cutoff_at': CUT, 'official_original_sha256': ORIGINAL}]}
        self.row = {'race_id': RACE, 'phase': 'FINAL_HOME', 'source': 'editorial_explicit',
                    'official_original_sha256': ORIGINAL, 'result_revision_sha256': RESULT,
                    'car': 3, 'registration_id': '012345',
                    'observed_at': '2026-12-03T11:22:00+09:00', 'reviewed_at': '2026-12-03T12:59:00+09:00',
                    'source_url': SOURCE_URL, 'source_sha256': 'd' * 64, 'review_sha256': 'e' * 64}

    def envelope(self, rows, **changes):
        body = {'schema': 'GORICAL_PROSPECTIVE_CHECKPOINT_ANNOTATIONS_V1', 'plan_sha256': PLAN,
                'frozen_at': FROZEN, 'annotations': rows} | changes
        return body | {'evidence_sha256': digest(body)}

    def write(self, rows, *, approve=True, **changes):
        packet = self.envelope(rows, **changes)
        self.file.write_text(json.dumps(packet), encoding='utf-8')
        if approve:
            self.approved.add(packet['evidence_sha256'])

    def load(self, at=AS_OF):
        with patch.object(checkpoint_annotations, '_REVIEWED_PACKET_DIGESTS', frozenset(self.approved), create=True):
            return checkpoint_annotations.load_annotations(self.repo, self.plan, as_of=at)

    def test_absent_fixed_file_means_no_annotations(self):
        self.assertEqual(self.load(), ())

    def test_exact_curated_rows_are_returned(self):
        continuity = self.row | {'source': 'editorial_continuity', 'phase': 'BELL',
                                 'source_url': SOURCE_URL.replace('://keirin.jp', '://www.keirin.jp')}
        self.write([self.row, continuity])
        self.assertEqual(self.load(), (self.row, continuity))

    def test_well_formed_but_self_approved_review_is_held(self):
        self.write([self.row], approve=False)
        with self.assertRaisesRegex(ValueError, 'REVIEW_NOT_PINNED'):
            self.load()

    def test_registration_and_content_tampering_hold_the_entire_packet(self):
        self.write([self.row], plan_sha256='0' * 64)
        with self.assertRaises(ValueError):
            self.load()
        envelope = self.envelope([self.row])
        envelope['annotations'][0] = self.row | {'car': 4}
        self.file.write_text(json.dumps(envelope), encoding='utf-8')
        with self.assertRaises(ValueError):
            self.load()

    def test_foreign_or_invalid_identity_holds(self):
        for changes in ({'race_id': '202612038602'}, {'phase': 'INITIAL'},
                        {'official_original_sha256': '1' * 64}, {'result_revision_sha256': 'bad'},
                        {'car': True}, {'car': 0}, {'registration_id': '000000'},
                        {'registration_id': '１２３４５６'}, {'review_sha256': None},
                        {'unexpected_metadata': 'some self-asserted provenance'}):
            with self.subTest(changes=changes):
                self.write([self.row | changes])
                with self.assertRaises(ValueError):
                    self.load()

    def test_ambiguous_or_duplicate_phase_evidence_holds(self):
        for other in (self.row, self.row | {'source': 'editorial_continuity', 'car': 4},
                      self.row | {'source': 'editorial_continuity', 'registration_id': '012346'},
                      self.row | {'source': 'editorial_continuity', 'result_revision_sha256': '2' * 64}):
            with self.subTest(other=other):
                self.write([self.row, other])
                with self.assertRaises(ValueError):
                    self.load()

    def test_observation_review_and_freeze_clocks_fail_closed(self):
        for valid_row, changes in (
            (self.row | {'observed_at': CUT}, {}),
            (self.row | {'reviewed_at': '2026-12-03T11:21:00+09:00'}, {}),
            (self.row | {'reviewed_at': '2026-12-03T13:01:00+09:00'}, {}),
            (self.row | {'observed_at': '2026-12-03T11:22:00'}, {}),
            (self.row, {'frozen_at': '2026-12-03T15:00:01+09:00'}),
        ):
            with self.subTest(row=valid_row, changes=changes):
                self.write([valid_row], **changes)
                with self.assertRaises(ValueError):
                    self.load()
        self.write([self.row])
        self.assertEqual(self.load('2026-12-03T04:00:00Z'), (self.row,))

    def test_unapproved_sources_fail_closed(self):
        for changes in (
            {'source': 'reviewed_video'}, {'source': 'self_reported'},
            {'source_url': SOURCE_URL.replace('keirin.jp', 'keirin.jp.example.org')},
            {'source_url': SOURCE_URL.replace('keirin.jp', 'arbitrary@keirin.jp')},
            {'source_url': SOURCE_URL.replace('https:', 'http:')},
            {'source_url': SOURCE_URL.replace('GIII', '../GIII')},
            {'source_url': SOURCE_URL + '?tracking=private'},
        ):
            with self.subTest(changes=changes):
                self.write([self.row | changes])
                with self.assertRaises(ValueError):
                    self.load()

    def test_unbounded_duplicate_keys_and_path_indirection_fail_closed(self):
        self.file.write_bytes(b' ' * 131_073)
        with self.assertRaises(ValueError):
            self.load()
        valid = json.dumps(self.envelope([self.row]))
        self.file.write_text('{"plan_sha256":"bad",' + valid[1:], encoding='utf-8')
        with self.assertRaises(ValueError):
            self.load()
        other = self.repo / 'different.json'
        other.write_text(valid, encoding='utf-8')
        self.file.unlink()
        self.file.symlink_to(other)
        with self.assertRaises(ValueError):
            self.load()
