from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from race_ai.gorical import lap_video_approvals as approvals
from race_ai.gorical.lap_segment_video import match_reviewed_laps
from research.chatgpt_dt_r1.policy import digest


DAY, RACE = '2026-12-03', '202612033811'
CUTOFF, RESULT_AT, APPROVED_AT = (DAY + suffix for suffix in ('T11:12:00Z', 'T11:28:00Z', 'T12:00:00Z'))
AT = datetime.fromisoformat(DAY + 'T12:30:00+00:00')
PIN, ARCHIVE = 'a' * 40, 'b' * 40
ORIGINAL, REVISION, VIDEO, REVIEW, RIGHTS = (char * 64 for char in '12345')


class GoricalLapVideoApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
        public = key.public_key()
        cls.public = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.key_pin = sha256(public.public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.path = self.repo / approvals.APPROVAL_ROOT / f'{DAY}.approvals.json'
        self.path.parent.mkdir(parents=True)
        self.original = dict(race_id=RACE, cutoff_at=CUTOFF, evidence_sha256=ORIGINAL)
        self.result = dict(race_id=RACE, day=DAY, cutoff_at=CUTOFF, result_at=RESULT_AT,
                           source_original_evidence_sha256=ORIGINAL, result_revision_evidence_sha256=REVISION,
                           riders=[dict(car=car, official_registration_id=f'10000{car}') for car in (1, 2, 3)],
                           result_rows=[dict(car=car, status='FINISHED') for car in (1, 2, 3)])
        self.private_body = dict(schema='GORICAL_LAP_VIDEO_REVIEW_V1', day_jst=DAY, race_id=RACE, cutoff_at=CUTOFF,
                                 original_evidence_sha256=ORIGINAL, result_revision_sha256=REVISION,
                                 available_at=APPROVED_AT, video_evidence_sha256=VIDEO, review_sha256=REVIEW,
                                 rights_sha256=RIGHTS, safe_report={'day_jst': DAY}, video_clock=dict(
                                     source_sha256='9' * 64, time_base_numerator=1, time_base_denominator=100,
                                     continuous_pts=[0, 2500], continuity_review_sha256=REVIEW), segments={
                                     'early': dict(start='FINAL_HOME', end='FINAL_BACK', crossings={
                                         '1': ['100001', [100, 104], [1224, 1230]]}),
                                     'final': dict(start='FINAL_HOME', end='GOAL', crossings={
                                         '1': ['100001', [100, 104], [2344, 2360]]}),
                                 })
        self.approval = dict(official_original_sha256=ORIGINAL, result_revision_sha256=REVISION,
                             video_evidence_sha256=VIDEO, review_sha256=REVIEW, rights_sha256=RIGHTS,
                             archive_commit=ARCHIVE, approved_at=APPROVED_AT, cipher_sha256='f' * 64)
        key_pin = patch.object(approvals.codec.storage, 'PINNED_OWNER_SPKI_SHA256', self.key_pin)
        key_pin.start()
        self.addCleanup(key_pin.stop)

    def write_manifest(self, rows):
        doc = dict(schema='GORICAL_LAP_VIDEO_APPROVALS_V1', day_jst=DAY, approvals=rows)
        doc['evidence_sha256'] = digest(doc)
        self.path.write_text(json.dumps(doc), encoding='utf8')

    def seal(self, body=None):
        raw = approvals.codec.seal_evidence(body or self.private_body, self.public, DAY, APPROVED_AT)
        self.write_manifest([dict(self.approval, cipher_sha256=sha256(raw).hexdigest())])
        return raw

    def read(self, result=None, at=AT):
        return approvals.read_approved_lap_review(self.repo, PIN, self.private, self.original, result or self.result, at)

    def test_protected_manifest_absence_future_other_revision_no_archive_or_key_access(self):
        with patch.object(approvals.records, '_check_archive_commit') as committed:
            self.assertEqual(approvals.load_approvals(self.repo, DAY, as_of=AT), ())
            self.assertIsNone(self.read())
            self.write_manifest([self.approval])
            self.assertIsNone(self.read(dict(self.result, result_revision_evidence_sha256='6' * 64)))
            self.assertIsNone(self.read(at=datetime.fromisoformat(DAY + 'T11:59:59Z')))
            committed.assert_not_called()
        self.assertEqual(approvals.load_approvals(self.repo, DAY, as_of=AT), (self.approval,))
        self.write_manifest([self.approval, dict(self.approval, cipher_sha256='e' * 64)])
        with self.assertRaises(ValueError):
            approvals.load_approvals(self.repo, DAY, as_of=AT)

    def test_exact_immutable_cipher_reads_and_direct_segment_binds_real_codec(self):
        raw = self.seal()
        with (patch.object(approvals.records, '_check_archive_commit') as committed,
              patch.object(approvals.archive, '_cmd', return_value=(0, '')) as ancestry,
              patch.object(approvals.archive, 'read_blob_bytes', return_value=raw) as read):
            review = self.read()
        committed.assert_any_call(self.repo, PIN)
        ancestry.assert_called_once_with(self.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                                         ARCHIVE, PIN, okay=True)
        self.assertEqual(read.call_args.args, (self.repo, ARCHIVE,
            f'state/keirin/research/gorical-video/v1/{DAY}/{sha256(raw).hexdigest()}.sealed.json'))
        prediction = {'mean_seconds': 11.25, 'p10_seconds': 11.0, 'p90_seconds': 11.5}
        self.assertEqual(review['intervals'], {'early': {'1': ('100001', (11.2, 11.3))},
                                               'final': {'1': ('100001', (22.4, 22.6))}})
        _, scores = match_reviewed_laps(review, self.original, self.result, {'early': {'1': prediction}}, AT)
        self.assertEqual(scores['early'][0]['predictive_80pct_relation'], 'CONTAINS_OBSERVED_INTERVAL')

    def test_wrong_cipher_ancestry_rights_clock_and_physical_markers_are_held(self):
        with (patch.object(approvals.records, '_check_archive_commit'),
              patch.object(approvals.archive, '_cmd', return_value=(0, '')) as ancestry,
              patch.object(approvals.archive, 'read_blob_bytes') as read):
            read.return_value = self.seal() + b'\n'
            with patch.object(approvals.codec, 'decrypt_evidence') as decrypt:
                with self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                    self.read()
                decrypt.assert_not_called()
            ancestry.return_value = (1, '')
            read.reset_mock()
            self.assertIsNone(self.read())
            read.assert_not_called()
            ancestry.return_value = (0, '')
            wrong_marker = deepcopy(self.private_body)
            wrong_marker['segments']['early']['end'] = 'GOAL'
            wrong_car = deepcopy(self.private_body)
            wrong_car['segments']['early']['crossings']['1'][0] = '100002'
            for packet in (wrong_marker, wrong_car, dict(self.private_body, rights_sha256='6' * 64),
                           dict(self.private_body, available_at=RESULT_AT), dict(self.private_body, raw_media='forbidden')):
                read.return_value = self.seal(packet)
                with self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                    self.read()

    def test_only_continuous_native_brackets_and_consistent_shared_crossings_are_admitted(self):
        with (patch.object(approvals.records, '_check_archive_commit'),
              patch.object(approvals.archive, '_cmd', return_value=(0, '')),
              patch.object(approvals.archive, 'read_blob_bytes') as read):
            for changed in ({'continuous_pts': [101, 3000]}, {'continuous_pts': [0, 2350]},
                            {'time_base_numerator': True}, {'time_base_denominator': 0},
                            {'time_base_numerator': 200}, {'source_sha256': 'video'},
                            {'continuity_review_sha256': '8' * 64}):
                packet = dict(self.private_body, video_clock=dict(self.private_body['video_clock'], **changed))
                read.return_value = self.seal(packet)
                with self.subTest(clock=changed), self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                    self.read()
            for segment, crossing in (
                ('early', ['100001', [104, 100], [1224, 1230]]),
                ('early', ['100001', [100, 104], [104, 1230]]),
                ('early', ['100001', [100, 104], [1200.0, 1230]]),
                ('early', ['100001', [11.2, 11.3]]),
                ('final', ['100001', [101, 104], [2344, 2360]]),
                ('final', ['100001', [100, 104], [1230, 2360]]),
            ):
                packet = deepcopy(self.private_body)
                packet['segments'][segment]['crossings']['1'] = crossing
                read.return_value = self.seal(packet)
                with self.subTest(segment=segment, crossing=crossing), self.assertRaises(ValueError):
                    self.read()
            packet = deepcopy(self.private_body)
            packet['segments']['early'] = dict(start='FINAL_HOME', end='FINAL_BACK', intervals={
                '1': ['100001', [11.2, 11.3]]})
            read.return_value = self.seal(packet)
            with self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                self.read()

    def test_manifest_digest_and_cipher_format_fail_closed(self):
        self.write_manifest([self.approval])
        original_manifest = self.path.read_text(encoding='utf8')
        for bad_manifest in (original_manifest.replace(APPROVED_AT, RESULT_AT),
                             original_manifest.replace('{', '{"day_jst":"2026-12-03",', 1)):
            self.path.write_text(bad_manifest, encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                approvals.load_approvals(self.repo, DAY, as_of=AT)
        invalid_codec_bytes = b'{"forged":"not owner-encrypted"}'
        self.write_manifest([dict(self.approval, cipher_sha256=sha256(invalid_codec_bytes).hexdigest())])
        with (patch.object(approvals.records, '_check_archive_commit'),
              patch.object(approvals.archive, '_cmd', return_value=(0, '')),
              patch.object(approvals.archive, 'read_blob_bytes', return_value=invalid_codec_bytes)):
            with self.assertRaisesRegex(ValueError, 'GORICAL_LAP_VIDEO_APPROVAL'):
                self.read()
