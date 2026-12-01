from hashlib import sha256
import unittest

from race_ai.gorical.origin import POLICY, evidence_report, retain_server_evidence, restore_server_evidence, verify_shadow_origin
from tests.test_keirin_github_origin_evidence import (
    CIPHER, HEAD, RUN_ID, archive_bytes, evidence_fixture, report_bytes,
)

WRITER = 'd' * 40
ROW = dict(slot_sha256='a'*64, cipher_sha256=sha256(CIPHER).hexdigest(),
           cutoff_at='2026-11-18T01:30:00+00:00', archive_commit='b'*40)


def packets(*, row=ROW, readback_row=None, archive_revision=WRITER):
    producer, reader = evidence_fixture()
    for role, packet, values in (('producer', producer, row), ('readback', reader, readback_row or row)):
        packet['run']['path'] = getattr(POLICY, role + '_workflow_path')
        packet['job']['name'] = getattr(POLICY, role + '_job_name')
        packet['artifact']['name'] = getattr(POLICY, role + '_artifact_name').format(run_id=RUN_ID)
        packet['archive_bytes'] = archive_bytes(getattr(POLICY, role + '_report_member'),
                                                report_bytes(evidence_report(role, [values], archive_revision)))
        packet['artifact']['digest'] = 'sha256:' + sha256(packet['archive_bytes']).hexdigest()
    return producer, reader


class GoricalOriginTests(unittest.TestCase):
    def verify(self, first, second, expected=ROW):
        return verify_shadow_origin(expected, raw_cipher=CIPHER, expected_run_id=str(RUN_ID),
                                    expected_code_sha=HEAD, archive_revision=WRITER, producer=first, readback=second)

    def test_independent_jobs_attest_exact_bytes_and_margin(self):
        proof = self.verify(*packets())
        self.assertEqual(proof['latest_server_evidence_at'], '2026-11-18T01:04:00+00:00')
        self.assertEqual(proof['artifact_ids'], [2001, 2002])
        self.assertNotIn('archive_bytes', proof)

    def test_late_readback_cannot_be_promoted_to_pre_cutoff(self):
        changed = dict(ROW, cutoff_at='2026-11-18T01:18:59Z')
        with self.assertRaisesRegex(ValueError, 'GORICAL_SERVER_PRE_CUTOFF'):
            self.verify(*packets(row=changed), expected=changed)

    def test_readback_must_match_slot_source_pin_and_cipher(self):
        first, second = packets(readback_row=dict(ROW, archive_commit='c'*40))
        with self.assertRaisesRegex(ValueError, 'GORICAL_READBACK_DOES_NOT_MATCH'):
            self.verify(first, second)
        second['job']['runner_id'] = first['job']['runner_id']
        with self.assertRaisesRegex(ValueError, 'GORICAL_INDEPENDENT_GITHUB_JOBS_REQUIRED'):
            self.verify(first, second)

    def test_retained_server_evidence_reaches_the_same_proof_after_artifacts_expire(self):
        first, second = packets()
        first['run']['secret_fixture_field'] = 'unneeded'
        wire = retain_server_evidence({'producer': first, 'readback': second})
        self.assertNotIn('secret_fixture_field', repr(wire))
        restored = restore_server_evidence(wire)
        self.assertEqual(self.verify(first, second), self.verify(restored['producer'], restored['readback']))
