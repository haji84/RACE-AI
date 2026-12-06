from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.policy import digest

from race_ai.gorical import certified_history_outcomes as outcomes
from race_ai.gorical.certified_history_future import SCHEMA
from race_ai.gorical.model import MODEL_VERSION


class CertifiedHistoryOutcomesTests(TestCase):
    def setUp(self):
        self.early, self.late = '202612062601', '202612062602'
        self.target_pin, self.result_pin = '1' * 40, '2' * 40
        self.early_cutoff = '2026-12-06T14:02:00+09:00'
        self.late_cutoff = '2026-12-06T16:12:00+09:00'
        self.deadline = datetime.fromisoformat('2026-12-06T13:47:00+09:00')
        self.ending = datetime.fromisoformat('2026-12-06T17:00:00+09:00')
        self.registration, self.scope = '3' * 64, '4' * 64
        self.input_at = '2026-12-06T12:05:00+09:00'
        self.sealed = b'cipher'
        self.sealed_at = '2026-12-06T13:07:00+09:00'
        self.selected = {
            self.early: dict(evidence_sha256='a' * 64, cutoff_at=self.early_cutoff),
            self.late: dict(evidence_sha256='b' * 64, cutoff_at=self.late_cutoff),
        }
        self.plan = dict(day='2026-12-06', target_scope_sha256=self.scope, input_at=self.input_at,
                         training_archive_commit='5' * 40, trials=1000)
        law = {'-'.join(order): 0. for order in permutations('1234', 3)}
        current = dict(law, **{'1-2-3': 1.})
        expanded = dict(law, **{'4-3-2': 1.})
        calibrated = {ticket: (2 * round(p * 1000) + 1) / 2024 for ticket, p in expanded.items()}
        self.roster = {str(i): f'official:{i:06}' for i in range(1, 5)}
        self.case = dict(race_id=self.early, cutoff_at=self.early_cutoff, roster=self.roster,
                         source_sha256='a' * 64, source_attestation_sha256='c' * 64,
                         training=[['d' * 64, 'e' * 64], ['d' * 64, 'f' * 64]],
                         additional_races=1, ability_changed=True,
                         trifecta={'current_7d': current, 'with_certified': expanded,
                                   'certified_half_count': calibrated})
        self.payload = dict(schema='GORICAL_OLDER_CERTIFIED_HISTORY_CAPTURE_PRIVATE_V1', cases=[self.case])
        self.report = dict(schema=SCHEMA, registration_sha256=self.registration,
                           source_scope_sha256=self.scope, target_archive_commit=self.target_pin,
                           training_archive_commit=self.plan['training_archive_commit'],
                           day=self.plan['day'], model_version=MODEL_VERSION, input_at=self.input_at, trials=1000,
                           started_at='2026-12-06T13:06:00+09:00', sealed_at=self.sealed_at,
                           readback_deadline=self.deadline.isoformat(), counts=dict(
                               registered=2, captured=1, source_held=1, with_added_history=1,
                               ability_changed=1, trifecta_distribution_changed=1),
                           frozen_cases_sha256=digest(self.payload))
        self.report['evidence_sha256'] = digest(self.report)
        self.report['metrics_cipher_sha256'] = sha256(self.sealed).hexdigest()
        self.proof = dict(schema=SCHEMA + '_SERVER_ATTESTATION', captured_evidence_sha256=self.report[
            'evidence_sha256'], frozen_cases_sha256=self.report['frozen_cases_sha256'],
            cipher_sha256=self.report['metrics_cipher_sha256'], target_archive_commit=self.target_pin,
            registration_sha256=self.registration, readback_complete_at='2026-12-06T13:08:00+09:00',
            deadline=self.deadline.isoformat(), counts=self.report['counts'].copy(), run_id=123, code_sha='6' * 40)
        self.proof['evidence_sha256'] = digest(self.proof)
        self.original_store = SimpleNamespace(repo=Path('.'), head=self.target_pin)
        self.result_store = SimpleNamespace(index=dict(originals=deepcopy(self.selected), results={
            self.early: [dict(evidence_sha256='7' * 64, observed_at='2026-12-06T14:10:00+09:00')],
        }), head=self.result_pin)
        self.start_patch('clock_now', patch.object(outcomes, '_now', return_value=self.ending))
        self.start_patch('scope_mock', patch.object(outcomes, '_read_scope', return_value=(
            self.plan, self.registration, self.original_store, self.selected, self.deadline)))
        self.start_patch('cipher_mock', patch.object(outcomes.codec, '_checked_cipher',
                                                    return_value={'observed_at': self.sealed_at}))
        self.start_patch('open_mock', patch.object(outcomes, 'open_score_metrics', return_value=self.payload))
        self.start_patch('ancestor', patch.object(outcomes.archive, '_cmd', return_value=(0, '')))
        self.start_patch('result_mock', patch.object(outcomes.records, 'RecordStore', return_value=self.result_store))
        self.start_patch('history_mock', patch.object(outcomes, 'OfficialHistory'))
        riders = [dict(car=int(car), official_registration_id=identity.removeprefix('official:'),
                       competition_points=None) for car, identity in self.roster.items()]
        self.target = dict(race_id=self.early, cutoff_at=self.early_cutoff,
                           source_attestation_sha256='c' * 64, race_class='S1', riders=riders)
        self.start_patch('source_mock', patch.object(outcomes, '_read_official_target',
                                                     return_value=(self.selected[self.early], None, None, self.target)))
        self.attach_truth = outcomes._attach_truth
        self.start_patch('truth_mock', patch.object(outcomes, '_attach_truth', return_value=([1, 2, 3, 4], '7' * 64)))

    def start_patch(self, name, context):
        setattr(self, name, context.start())
        self.addCleanup(context.stop)

    def score(self):
        return outcomes.score_captured_history(Path('.'), self.result_pin, b'owner', self.proof,
                                               self.report, self.sealed)

    def test_final_actual_selected_cutoff_gates_result_even_if_last_target_not_captured(self):
        self.clock_now.return_value = datetime.fromisoformat(self.late_cutoff)
        with self.assertRaisesRegex(ValueError, 'OUTCOMES_BEFORE_SELECTED_CUTOFF'):
            self.score()
        self.result_mock.assert_not_called()
        self.history_mock.assert_not_called()
        self.open_mock.assert_not_called()

    def test_uses_same_normal_finish_for_all_three_arms_and_returns_no_race_material(self):
        report = self.score()
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['counts']['registered'], 2)
        self.assertEqual(report['counts']['source_held'], 1)
        self.assertEqual(report['metrics']['current_7d']['hit1'], 1)
        self.assertEqual(report['metrics']['current_7d']['hit12'], 1)
        self.assertEqual(report['metrics']['with_certified']['hit1'], 0)
        self.assertGreater(report['metrics']['with_certified']['log_loss'],
                           report['metrics']['certified_half_count']['log_loss'])
        self.assertFalse(report['production_promoted'])
        for text in (self.early, self.late, self.roster['1'], '1-2-3'):
            self.assertNotIn(text, repr(report))
        self.truth_mock.assert_called_once()

    def test_dated_venue_study_scores_the_same_frozen_cohort_with_paired_top_one(self):
        self.plan.update(variant='RETAINED_DATED_KOKURA_VENUE_V1',
                         primary_arms=['with_certified', 'with_dated_venue'], minimum_public_matches=1)
        self.case['dated_venue'] = {'history_races': 1, 'training': ['9' * 64, 'f' * 64]}
        self.case['trifecta']['with_dated_venue'] = self.case['trifecta']['current_7d'].copy()
        self.report['variant'] = self.plan['variant']
        self.report['counts'].update(with_dated_venue_history=1, dated_venue_distribution_changed=1)
        self.report['frozen_cases_sha256'] = digest(self.payload)
        self.report['evidence_sha256'] = digest({key: value for key, value in self.report.items()
                                                 if key not in ('evidence_sha256', 'metrics_cipher_sha256')})
        self.proof.update(captured_evidence_sha256=self.report['evidence_sha256'],
                          frozen_cases_sha256=self.report['frozen_cases_sha256'], counts=self.report['counts'].copy())
        self.proof['evidence_sha256'] = digest({key: value for key, value in self.proof.items() if key != 'evidence_sha256'})
        result = self.score()
        self.assertEqual(result['paired_hit1'], {'gains': 1, 'losses': 0})
        self.assertEqual(result['metrics']['with_dated_venue']['hit1'], 1)
        self.assertFalse(result['eligible_for_promotion'])
        self.plan['minimum_public_matches'] = 5
        held = self.score()
        self.assertEqual(held['metrics'], {})
        self.assertNotIn('paired_hit1', held)
        self.assertFalse(held['paired_metrics_published'])

    def test_changed_original_and_missing_revision_hold_without_reauthentication(self):
        self.result_store.index['originals'][self.early]['cutoff_at'] = self.late_cutoff
        self.assertEqual(self.score()['counts']['original_changed_held'], 1)
        self.result_store.index['originals'][self.early] = self.selected[self.early]
        del self.result_store.index['results'][self.early]
        report = self.score()
        self.assertEqual(report['counts']['result_missing_held'], 1)
        self.assertEqual(report['metrics'], {})
        self.source_mock.assert_not_called()
        self.truth_mock.assert_not_called()

    def test_original_reread_must_match_frozen_roster_and_attestation(self):
        self.target['riders'][0]['official_registration_id'] = '000099'
        self.assertEqual(self.score()['counts']['original_changed_held'], 1)
        self.truth_mock.assert_not_called()

    def test_changed_attestation_bindings_fail_before_result_store_access(self):
        self.proof['frozen_cases_sha256'] = '8' * 64
        self.proof['evidence_sha256'] = digest({k: v for k, v in self.proof.items() if k != 'evidence_sha256'})
        with self.assertRaisesRegex(ValueError, 'OUTCOMES_CAPTURE_BINDING'):
            self.score()
        self.result_mock.assert_not_called()
        self.open_mock.assert_not_called()

    def test_rejects_divergent_result_archive_before_reading_its_index(self):
        self.ancestor.return_value = 1, ''
        with self.assertRaisesRegex(ValueError, 'OUTCOMES_ARCHIVE_LINEAGE'):
            self.score()
        self.result_mock.assert_not_called()

    def test_does_not_backfill_older_revision_when_latest_is_not_visible_at_as_of(self):
        self.result_store.index['results'][self.early].append(
            dict(evidence_sha256='9' * 64, observed_at=self.ending.isoformat()))
        report = self.score()
        self.assertEqual(report['counts']['result_not_yet_visible_held'], 1)
        self.truth_mock.assert_not_called()

    def test_failed_original_reauthentication_has_its_own_hold_reason(self):
        self.source_mock.side_effect = ValueError('OFFICIAL_SOURCE_PROOF_UNAVAILABLE')
        counts = self.score()['counts']
        self.assertEqual(counts['original_unverified_held'], 1)
        self.assertEqual(counts['original_changed_held'], 0)
        self.truth_mock.assert_not_called()

    def test_unverified_or_tied_result_is_held_for_every_arm(self):
        self.truth_mock.side_effect = ValueError('GORICAL_CERTIFIED_EVALUATION_TRUTH')
        report = self.score()
        self.assertEqual(report['counts']['result_unverified_held'], 1)
        self.assertEqual(report['metrics'], {})


    def test_only_bound_admitted_nonnormal_results_are_terminal_holds(self):
        self.truth_mock.side_effect = self.attach_truth
        row = dict(race_id=self.early, day=self.plan['day'], race_class='S1',
                   cutoff_at=self.early_cutoff,
                   riders=self.target['riders'],
                   source_admission_status='ADMITTED', result_admission_status='ADMITTED',
                   official_result_authenticated=True, result_at='2026-12-06T14:10:00+09:00',
                   source_original_evidence_sha256='a' * 64,
                   result_revision_evidence_sha256='7' * 64,
                   result_rows=[dict(car=car, rank=rank, status='FINISHED')
                                for car, rank in enumerate((1, 1, 3, 4), 1)])
        reader = self.history_mock.return_value
        for name in ('tie', 'disqualification', 'bad_revision', 'late', 'bad_roster', 'missing_finish',
                     'bad_status', 'bad_places', 'duplicate_car'):
            with self.subTest(name=name):
                result = deepcopy(row)
                if name == 'disqualification':
                    result['result_rows'] = [dict(car=car, rank=car, status='FINISHED') for car in range(1, 4)]
                    result['result_rows'].append(dict(car=4, rank=None, status='DISQUALIFIED'))
                if name == 'bad_revision':
                    result['result_revision_evidence_sha256'] = '8' * 64
                if name == 'late':
                    result['result_at'] = self.ending.isoformat()
                if name == 'bad_roster':
                    result['riders'][0]['official_registration_id'] = '000099'
                if name == 'missing_finish':
                    result['result_rows'].pop()
                if name == 'bad_status':
                    result['result_rows'][-1]['status'] = 'UNKNOWN'
                if name == 'bad_places':
                    result['result_rows'][-1]['rank'] = 2
                if name == 'duplicate_car':
                    result['result_rows'][-1]['car'] = 1
                reader._latest = Mock(return_value=result)
                report = self.score()
                terminal = int(name in ('tie', 'disqualification'))
                self.assertEqual(report['counts'].get('result_nonnormal_held', 0), terminal)
                self.assertEqual(report['counts']['result_unverified_held'], 1 - terminal)
                self.assertEqual(report['metrics'], {})
