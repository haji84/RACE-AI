from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from race_ai.gorical.origin import (POLICY, READBACK_RETRY_SOURCES, evidence_report, require_source_ready_dispatch,
                                    retain_server_evidence, restore_server_evidence, verify_shadow_origin)
from scripts import keirin_gorical_shadow as cli
from tests.test_keirin_github_origin_evidence import (
    API, CIPHER, HEAD, RUN_ID, archive_bytes, evidence_fixture, report_bytes,
)

WRITER = 'd' * 40
BOT = dict(login='github-actions[bot]', id=41898282, type='Bot')
ROW = dict(slot_sha256='a'*64, cipher_sha256=sha256(CIPHER).hexdigest(),
           cutoff_at='2026-11-18T01:30:00+00:00', archive_commit='b'*40)


def packets(*, row=ROW, readback_row=None, archive_revision=WRITER, readback_pace=None, readback_ordered=None,
            readback_final_lap=None, readback_early_half_lap=None, readback_first_home=None, other_row=None):
    producer, reader = evidence_fixture()
    for role, packet, values in (('producer', producer, row), ('readback', reader, readback_row or row)):
        packet['run']['path'] = getattr(POLICY, role + '_workflow_path')
        packet['job']['name'] = getattr(POLICY, role + '_job_name')
        packet['artifact']['name'] = getattr(POLICY, role + '_artifact_name').format(run_id=RUN_ID)
        extra = {'pace_trials': readback_pace} if role == 'readback' and readback_pace is not None else {}
        if role == 'readback' and readback_ordered is not None:
            extra['ordered_mc_calibration_trials'] = readback_ordered
        if role == 'readback' and readback_final_lap is not None:
            extra['final_lap_slots'] = readback_final_lap
        if role == 'readback' and readback_early_half_lap is not None:
            extra['early_half_lap_slots'] = readback_early_half_lap
        if role == 'readback' and readback_first_home is not None:
            extra['first_home_trials'] = readback_first_home
        rows = [values] if other_row is None else [values, other_row]
        packet['archive_bytes'] = archive_bytes(getattr(POLICY, role + '_report_member'),
                                                report_bytes(evidence_report(role, rows, archive_revision, **extra)))
        packet['artifact']['digest'] = 'sha256:' + sha256(packet['archive_bytes']).hexdigest()
    return producer, reader


def retry_packets(*, row=ROW, archive_revision=WRITER):
    producer, reader = packets(row=row, archive_revision=archive_revision)
    producer['run']['conclusion'] = 'failure'
    producer['failed_readback'] = dict(reader['job'], conclusion='failure')
    run_url = f'{API}/actions/runs/{RUN_ID + 1}'
    reader['run'].update(id=RUN_ID + 1, url=run_url, head_sha='e' * 40, event='workflow_dispatch',
                         created_at='2026-11-18T01:05:00Z')
    reader['job'].update(run_id=RUN_ID + 1, run_url=run_url, head_sha='e' * 40,
                         started_at='2026-11-18T01:07:00Z', completed_at='2026-11-18T01:09:00Z')
    reader['artifact'].update(name=POLICY.readback_artifact_name.format(run_id=RUN_ID + 1),
                              created_at='2026-11-18T01:08:00Z')
    reader['artifact']['workflow_run'].update(id=RUN_ID + 1, head_sha='e' * 40)
    with_source = dict(evidence_report('readback', [row], archive_revision),
                       retry_source=dict(run_id=str(RUN_ID), attempt=1, code_sha=HEAD))
    reader['archive_bytes'] = archive_bytes(POLICY.readback_report_member, report_bytes(with_source))
    reader['artifact']['digest'] = 'sha256:' + sha256(reader['archive_bytes']).hexdigest()
    return producer, reader


def register_retry_fixture(first, archive_revision=WRITER):
    return patch.dict(READBACK_RETRY_SOURCES, {(RUN_ID, 1): (
        HEAD, archive_revision, sha256(first['archive_bytes']).hexdigest(), first['failed_readback']['id'])})


class GoricalOriginTests(unittest.TestCase):
    def verify(self, first, second, expected=ROW, **options):
        return verify_shadow_origin(expected, raw_cipher=CIPHER, expected_run_id=str(RUN_ID),
                                    expected_code_sha=HEAD, archive_revision=WRITER, producer=first, readback=second,
                                    **options)

    def test_independent_jobs_attest_exact_bytes_and_margin(self):
        proof = self.verify(*packets())
        self.assertEqual(proof['latest_server_evidence_at'], '2026-11-18T01:04:00+00:00')
        self.assertEqual(proof['artifact_ids'], [2001, 2002])
        self.assertNotIn('archive_bytes', proof)

    def test_retry_binds_the_preserved_forecast_to_a_new_independent_clock(self):
        first, second = retry_packets()
        with self.assertRaises(ValueError):
            self.verify(first, second)
        with self.assertRaisesRegex(ValueError, 'GORICAL_READBACK_RETRY_SOURCE_NOT_REGISTERED'):
            self.verify(first, second, allow_readback_retry=True)
        with register_retry_fixture(first):
            proof = self.verify(first, second, allow_readback_retry=True)
            self.assertEqual(proof['run_id'], str(RUN_ID))
            self.assertEqual(proof['code_sha'], HEAD)
            self.assertEqual(proof['readback_retry'], dict(run_id=str(RUN_ID + 1), attempt=1, code_sha='e' * 40))
            self.assertEqual(proof['latest_server_evidence_at'], '2026-11-18T01:09:00+00:00')
            restored = restore_server_evidence(retain_server_evidence({'producer': first, 'readback': second}))
            self.assertEqual(self.verify(restored['producer'], restored['readback'], allow_readback_retry=True), proof)
            restored['producer']['failed_readback']['completed_at'] = '2026-11-18T01:06:00Z'
            with self.assertRaisesRegex(ValueError, 'GORICAL_READBACK_RETRY_SOURCE_NOT_REGISTERED'):
                self.verify(restored['producer'], restored['readback'], allow_readback_retry=True)

    def test_retry_rejects_a_nonindependent_reader_or_a_readback_after_t15(self):
        first, second = retry_packets()
        second['job']['runner_id'] = first['job']['runner_id']
        with self.assertRaisesRegex(ValueError, 'GORICAL_INDEPENDENT_GITHUB_JOBS_REQUIRED'):
            self.verify(first, second, allow_readback_retry=True)
        late = dict(ROW, cutoff_at='2026-11-18T01:23:59+00:00')
        first, second = retry_packets(row=late)
        with register_retry_fixture(first), self.assertRaisesRegex(ValueError, 'GORICAL_SERVER_PRE_CUTOFF'):
            self.verify(first, second, expected=late, allow_readback_retry=True)

    def test_only_a_slot_bound_independent_pace_digest_enters_the_receipt(self):
        trials = {ROW['slot_sha256']: '8' * 64}
        first, second = packets(readback_pace=trials)
        saved = retain_server_evidence({'producer': first, 'readback': second})
        restored = restore_server_evidence(saved)
        proof = self.verify(restored['producer'], restored['readback'])
        self.assertEqual(proof['pace_trial_sha256'], '8' * 64)
        self.assertNotIn('pace_trial_sha256', self.verify(*packets()))
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_PACE_REPORT_INVALID'):
            evidence_report('readback', [ROW], WRITER, pace_trials={'9' * 64: '8' * 64})
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_PACE_REPORT_INVALID'):
            evidence_report('producer', [ROW], WRITER, pace_trials=trials)

    def test_independent_ordered_calibration_digest_survives_origin_replay(self):
        trials = {ROW['slot_sha256']: '6' * 64}
        first, second = packets(readback_ordered=trials)
        restored = restore_server_evidence(retain_server_evidence({'producer': first, 'readback': second}))
        proof = self.verify(restored['producer'], restored['readback'])
        self.assertEqual(proof['ordered_mc_calibration_sha256'], trials[ROW['slot_sha256']])
        self.assertNotIn('ordered_mc_calibration_sha256', self.verify(*packets()))
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_ORDERED_MC_REPORT_INVALID'):
            evidence_report('readback', [ROW], WRITER, ordered_mc_calibration_trials={'9' * 64: '8' * 64})
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_ORDERED_MC_REPORT_INVALID'):
            evidence_report('producer', [ROW], WRITER, ordered_mc_calibration_trials=trials)

    def test_first_home_digest_requires_the_exact_slot_and_strict_independent_runner_proof(self):
        digest_by_slot = {ROW['slot_sha256']: '7' * 64}
        first, second = packets(readback_first_home=digest_by_slot)
        saved = retain_server_evidence({'producer': first, 'readback': second})
        to_verify = restore_server_evidence(saved)
        proof = self.verify(to_verify['producer'], to_verify['readback'])
        self.assertEqual(proof['first_home_trial_sha256'], '7' * 64)
        second['job'].pop('runner_id')
        self.assertNotIn('first_home_trial_sha256', self.verify(first, second))
        boundary = dict(ROW, cutoff_at='2026-11-18T01:19:00+00:00')
        boundary_proof = self.verify(*packets(row=boundary, readback_first_home=digest_by_slot), expected=boundary)
        self.assertNotIn('first_home_trial_sha256', boundary_proof)
        for role, trials in (('producer', digest_by_slot), ('readback', {'9' * 64: '7' * 64})):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_FIRST_HOME_REPORT_INVALID'):
                evidence_report(role, [ROW], WRITER, first_home_trials=trials)

    def test_independent_final_lap_marker_survives_origin_replay(self):
        marked = [ROW['slot_sha256']]
        first, second = packets(readback_final_lap=marked)
        restored = restore_server_evidence(retain_server_evidence({'producer': first, 'readback': second}))
        proof = self.verify(restored['producer'], restored['readback'])
        self.assertIs(proof['baseline_final_lap_verified'], True)
        self.assertEqual(proof, self.verify(first, second))
        self.assertNotIn('baseline_final_lap_verified', self.verify(*packets()))

        other = dict(ROW, slot_sha256='9' * 64)
        first, second = packets(readback_final_lap=[other['slot_sha256']], other_row=other)
        self.assertNotIn('baseline_final_lap_verified', self.verify(first, second))
        self.assertIs(self.verify(first, second, expected=other)['baseline_final_lap_verified'], True)

    def test_final_lap_report_requires_unique_members_of_the_readback_rows(self):
        first = ROW['slot_sha256']
        second = '9' * 64
        rows = [ROW, dict(ROW, slot_sha256=second)]
        for role, slots in (('producer', [first]), ('readback', []), ('readback', (first,)),
                            ('readback', [first, first]), ('readback', ['0' * 64]),
                            ('readback', ['A' * 64]), ('readback', [[]])):
            with self.subTest(role=role, slots=slots):
                with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_FINAL_LAP_REPORT_INVALID'):
                    evidence_report(role, rows, WRITER, final_lap_slots=slots)

        report = evidence_report('readback', rows, WRITER, final_lap_slots=[first, second])
        self.assertEqual(report['final_lap_slots'], [second, first])
        self.assertNotIn('final_lap_slots', evidence_report('readback', rows, WRITER))

    def test_early_half_lap_requires_same_slot_with_a_verified_full_lap(self):
        first, second = ROW['slot_sha256'], '9' * 64
        other = dict(ROW, slot_sha256=second)
        for role, full, early in (
            ('producer', None, [first]),
            ('readback', None, [first]),
            ('readback', [first], [second]),
            ('readback', [first], [first, first]),
            ('readback', [first], {'slot': first}),
        ):
            with self.subTest(role=role, full=full, early=early):
                with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_EARLY_HALF_LAP_REPORT_INVALID'):
                    evidence_report(role, [ROW, other], WRITER, final_lap_slots=full, early_half_lap_slots=early)

        producer, independent = packets(readback_final_lap=[first, second],
                                        readback_early_half_lap=[first], other_row=other)
        restored = restore_server_evidence(retain_server_evidence({'producer': producer, 'readback': independent}))
        proof = self.verify(restored['producer'], restored['readback'])
        self.assertIs(proof['baseline_early_half_lap_verified'], True)
        self.assertIs(proof['baseline_final_lap_verified'], True)
        full_only = self.verify(restored['producer'], restored['readback'], expected=other)
        self.assertIs(full_only['baseline_final_lap_verified'], True)
        self.assertNotIn('baseline_early_half_lap_verified', full_only)
        self.assertNotIn('baseline_early_half_lap_verified', self.verify(*packets()))

    def test_early_half_lap_proof_requires_distinct_runner_metadata_and_strict_margin(self):
        marked = [ROW['slot_sha256']]
        producer, independent = packets(readback_final_lap=marked, readback_early_half_lap=marked)
        independent['job'].pop('runner_id')
        legacy = self.verify(producer, independent)
        self.assertIs(legacy['baseline_final_lap_verified'], True)
        self.assertNotIn('baseline_early_half_lap_verified', legacy)

        boundary = dict(ROW, cutoff_at='2026-11-18T01:19:00+00:00')
        proof = self.verify(*packets(row=boundary, readback_final_lap=marked, readback_early_half_lap=marked),
                            expected=boundary)
        self.assertIs(proof['baseline_final_lap_verified'], True)
        self.assertNotIn('baseline_early_half_lap_verified', proof)

    def test_origin_rejects_noncanonical_final_lap_marker_in_readback_archive(self):
        other = dict(ROW, slot_sha256='9' * 64)
        rows = [ROW, other]
        first, second = packets(other_row=other)
        report = evidence_report('readback', rows, WRITER, final_lap_slots=[ROW['slot_sha256'], other['slot_sha256']])
        report['final_lap_slots'].reverse()
        second['archive_bytes'] = archive_bytes(POLICY.readback_report_member, report_bytes(report))
        second['artifact']['digest'] = 'sha256:' + sha256(second['archive_bytes']).hexdigest()

        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_REPORT_ROLE_OR_SCHEMA'):
            self.verify(first, second)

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

    def test_only_github_actions_bot_dispatch_receipts_can_be_retained_and_replayed(self):
        first, second = packets()
        for packet in (first, second):
            packet['run'].update(event='repository_dispatch', actor=BOT.copy())
        proof = self.verify(first, second)
        saved = retain_server_evidence({'producer': first, 'readback': second})
        restored = restore_server_evidence(saved)
        self.assertEqual(self.verify(restored['producer'], restored['readback']), proof)
        restored['readback']['run']['actor']['id'] = 1234
        with self.assertRaisesRegex(ValueError, 'GORICAL_ORIGIN_DISPATCH_ACTOR'):
            self.verify(restored['producer'], restored['readback'])

    def test_only_retained_early_attestations_emit_the_pinned_pages_revision(self):
        for event, revision, count, output in (
            ('repository_dispatch', WRITER, 2, f'preview_revision={WRITER}\n'),
            ('repository_dispatch', None, 0, ''),
            ('workflow_run', WRITER, 2, ''),
        ):
            with self.subTest(event=event, count=count), TemporaryDirectory() as subdir:
                env_file = Path(subdir) / 'output'
                env_file.touch()
                report = dict(verified_origin_revision=revision, genuine_gorical_pre_cutoff_originals=count)
                with (patch.dict('os.environ', {'GITHUB_EVENT_NAME': event, 'GITHUB_OUTPUT': str(env_file)}),
                      patch.object(cli, '_trusted', return_value=(str(RUN_ID), HEAD)),
                      patch.object(cli, '_attest', return_value=report), redirect_stdout(StringIO())):
                    self.assertEqual(cli.main(['attest', '--repo', '.', '--archive-revision', WRITER]), 0)
                self.assertEqual(env_file.read_text(), output)

    def test_protected_dispatch_jobs_require_the_exact_bot_and_source_notice(self):
        with TemporaryDirectory() as subdir:
            event = Path(subdir) / 'event.json'
            env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': POLICY.repository_full_name,
                   'GITHUB_REPOSITORY_ID': str(POLICY.repository_id), 'GITHUB_REF': POLICY.allowed_ref,
                   'GITHUB_REF_PROTECTED': 'true', 'GITHUB_WORKFLOW_REF':
                       f'{POLICY.repository_full_name}/{cli.WORKFLOW}@{POLICY.allowed_ref}',
                   'GITHUB_EVENT_NAME': 'repository_dispatch', 'GITHUB_JOB': 'freeze',
                   'GITHUB_RUN_ID': str(RUN_ID), 'GITHUB_SHA': HEAD,
                   'GITHUB_ACTOR': BOT['login'], 'GITHUB_ACTOR_ID': str(BOT['id']), 'GITHUB_EVENT_PATH': str(event)}
            notice = dict(action='keirin-official-sp-source-ready', sender=BOT.copy())
            for action, actor, wanted in ((notice['action'], BOT['login'], True),
                                          ('keirin-official-sp-settled', BOT['login'], False),
                                          (notice['action'], 'untrusted', False)):
                with self.subTest(action=action, actor=actor):
                    event.write_text(json.dumps(dict(notice, action=action)))
                    with (patch.dict('os.environ', dict(env, GITHUB_ACTOR=actor), clear=True),
                          patch.object(cli, '_cmd', return_value=(0, HEAD))):
                        if wanted:
                            self.assertEqual(cli._trusted(Path('.'), 'freeze'), (str(RUN_ID), HEAD))
                        else:
                            with self.assertRaisesRegex(ValueError, 'GORICAL_UNTRUSTED_DISPATCH'):
                                cli._trusted(Path('.'), 'freeze')

            early = dict(notice, action='keirin-gorical-early-source-ready',
                         repository={'id': POLICY.repository_id, 'full_name': POLICY.repository_full_name},
                         client_payload={'day': '2026-12-02', 'run_id': RUN_ID, 'run_attempt': 1, 'head_sha': HEAD})
            event.write_text(json.dumps(early))
            with (patch.dict('os.environ', env, clear=True), patch.object(cli, '_cmd', return_value=(0, HEAD))):
                self.assertEqual(cli._trusted(Path('.'), 'freeze'), (str(RUN_ID), HEAD))
                with self.assertRaisesRegex(ValueError, 'GORICAL_UNTRUSTED_DISPATCH'):
                    require_source_ready_dispatch(env, allow_supplement=True)
                with patch.dict('os.environ', {'GORICAL_P1_SUPPLEMENT_NOTICE': '{}'}):
                    with self.assertRaisesRegex(ValueError, 'GORICAL_SUPPLEMENT_WORKFLOW_BINDING'):
                        cli._trusted(Path('.'), 'freeze')
                event.write_text(json.dumps(dict(early, repository={'id': 1})))
                with self.assertRaisesRegex(ValueError, 'GORICAL_OFFICIAL_SOURCE_EVENT'):
                    cli._trusted(Path('.'), 'freeze')
