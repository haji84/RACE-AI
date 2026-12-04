from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from itertools import permutations
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from race_ai.gorical import ordered_mc_replay as replay
from race_ai.gorical.evolution import ordered_mc_calibration_study
from race_ai.gorical.model import MODEL_VERSION, SimulationConfig
from research.chatgpt_dt_r1.policy import digest
from scripts import keirin_gorical_replay_ordered_mc as nightly
from scripts.keirin_gorical_score import MATCHED_REVIEW_CRON


DAY, RACE = '2026-12-10', '202612100101'
PIN, FROZEN_PIN, REVIEW_PIN = 'a' * 40, 'b' * 40, 'c' * 40
CUTOFF = f'{DAY}T03:00:00+00:00'
AT = datetime(2026, 12, 10, 4, tzinfo=timezone.utc)


class RetainedOrderedMCNightlyTests(TestCase):
    def test_requires_protected_schedule_and_waits_without_opening_archive(self):
        with TemporaryDirectory() as folder:
            event = Path(folder) / 'event.json'
            event.write_text(json.dumps({'schedule': MATCHED_REVIEW_CRON}))
            runtime = dict(nightly.GENUINE_RUNTIME, GITHUB_EVENT_NAME='schedule', GITHUB_SERVER_URL='https://github.com',
                           GITHUB_EVENT_PATH=str(event), RUNNER_ENVIRONMENT='github-hosted',
                           RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture')
            for environment, result, expected in (
                (runtime, 0, 'HELD_ORDERED_MC_REPLAY_AWAITING_POST_STUDY_RESULTS'),
                (dict(runtime, GITHUB_EVENT_NAME='workflow_dispatch'), 2, 'HELD_ORDERED_MC_REPLAY'),
            ):
                with (self.subTest(expected=expected), patch.dict(os.environ, environment, clear=True),
                      patch.object(nightly, 'datetime') as now,
                      patch.object(nightly.official, 'fetch_partial_head') as fetch, redirect_stdout(StringIO()) as out):
                    now.now.return_value = AT
                    self.assertEqual(nightly.main(), result)
                    self.assertEqual(json.loads(out.getvalue())['state'], expected)
                    self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture')
                    fetch.assert_not_called()


class RetainedOrderedMCReplayTests(TestCase):
    def setUp(self):
        self.selection = dict(
            state='RESEARCH_ORDERED_MC_ADOPTED', selected_law='half_count', decision_at=f'{DAY}T01:00:00Z',
            review_archive_commit=REVIEW_PIN, study_last_day='2026-12-09',
            review_evidence_sha256='d' * 64, study_sha256=ordered_mc_calibration_study()['study_sha256'],
            operational_model_changed=False)
        self.row = dict(slot_sha256='e' * 64, cutoff_at=CUTOFF, archive_commit=FROZEN_PIN, cipher_sha256='f' * 64)
        self.proof = dict(evidence_sha256='1' * 64, latest_server_evidence_at=f'{DAY}T02:05:00Z')
        self.original = dict(race_id=RACE, evidence_sha256='2' * 64)
        trifecta = {'-'.join(order): float(order == ('2', '3', '1')) for order in permutations('123')}
        exacta = {ticket[:3]: mass for ticket, mass in trifecta.items()}
        forecast = dict(model_version=MODEL_VERSION, simulation={'trials': 1000}, config=SimulationConfig().forecast_config(),
                        trifecta=trifecta, exacta=exacta, marginals=dict.fromkeys('123', {}),
                        phases={'GOAL': {'leader': {'1': 0.0, '2': 1.0, '3': 0.0}},
                                'FINAL_BACK': {'leader': {'1': 0.2, '2': 0.3, '3': 0.5}}})
        self.payload = dict(race_id=RACE, day_jst=DAY, input_at=f'{DAY}T02:00:00Z', cutoff_at=CUTOFF,
                            archive_commit=FROZEN_PIN, source_record_sha256=digest(self.original),
                            forecast_sha256=digest(forecast), forecast=forecast)
        self.revision = '3' * 64
        self.result = dict(race_id=RACE, day=DAY, venue_code='01', result_revision_evidence_sha256=self.revision,
                           result_source_sha256='4' * 64, source_original_evidence_sha256='2' * 64,
                           cutoff_at=CUTOFF, result_at=f'{DAY}T03:25:00Z', source_admission_status='ADMITTED',
                           result_admission_status='ADMITTED', official_result_authenticated=True,
                           riders=[dict(car=n, official_registration_id=str(n), competition_points=None)
                                   for n in range(1, 4)],
                           result_rows=[dict(car=n, rank=n, status='FINISHED') for n in range(1, 4)],
                           official_back_leader_car=2)

    def run_ordered(self, *, review=None, records=None, ancestry=0, decrypt_error=None, result=None, index=None):
        records = [(self.row, b'fixture', self.proof)] if records is None else records
        self.lookup = Mock(return_value=(self.original, self.result if result is None else result, [self.revision]))
        store = SimpleNamespace(head=PIN, day=DAY, index={'results': {} if index is None else index})
        with (patch.object(replay.archive, '_cmd', return_value=(ancestry, '')) as git,
              patch.object(replay.official, 'RecordStore', return_value=store),
              patch.object(replay, '_official_lookups', return_value=(self.lookup, None, None)),
              patch.object(replay, '_verified_payload', side_effect=decrypt_error,
                           return_value=(self.row, self.payload))):
            report = replay.run_retained_ordered_mc_replay(
                '.', DAY, PIN, b'fixture', iter(records), self.selection if review is None else review, at=AT)
        return report, git

    def test_half_count_and_rollback_score_the_same_official_result(self):
        report, git = self.run_ordered()
        git.assert_called_once_with('.', '--no-replace-objects', 'merge-base', '--is-ancestor',
                                    REVIEW_PIN, FROZEN_PIN, okay=True)
        self.lookup.assert_called_once_with(RACE)
        self.assertEqual((report['eligible_originals'], report['scored'], report['holds']), (1, 1, {}))
        self.assertLess(report['selected_scores']['trifecta']['log_loss'], report['current_scores']['trifecta']['log_loss'])
        self.assertEqual(report['selected_scores']['back_leader'], report['current_scores']['back_leader'])
        self.assertEqual(report['race_evidence'][0]['official_result_revision_sha256'], self.revision)
        self.assertNotIn(RACE, str(report['race_evidence']))

        rollback = dict(self.selection, state='RESEARCH_ORDERED_MC_ROLLED_BACK', selected_law='current')
        reverted, _ = self.run_ordered(review=rollback)
        self.assertEqual(reverted['selected_scores'], reverted['current_scores'])
        self.assertEqual(reverted['current_scores'], report['current_scores'])

    def test_t15_ancestry_duplicate_and_invalid_origin_are_held_before_result_lookup(self):
        for options, hold in (
            (dict(review=dict(self.selection, decision_at=f'{DAY}T02:45:00Z')), 'review_not_known_by_t15'),
            (dict(review=dict(self.selection, decision_at=f'{DAY}T02:01:00Z')), 'review_after_frozen_input'),
            (dict(ancestry=1), 'review_not_in_frozen_archive'),
            (dict(ancestry=128), 'review_frozen_archive_unavailable'),
            (dict(records=[(self.row, b'x', self.proof)] * 2), 'duplicate_verified_race'),
            (dict(decrypt_error=ValueError('fixture authentication')), 'origin_or_cipher_held'),
        ):
            with self.subTest(hold=hold):
                report, _ = self.run_ordered(**options)
                self.assertEqual((report['eligible_originals'], report['scored']), (0, 0))
                self.assertIn(hold, report['holds'])
                self.lookup.assert_not_called()

    def test_future_official_revision_in_pin_prevents_any_partial_scoring(self):
        for observed in (AT.isoformat(), f'{DAY}T04:01:00Z'):
            with self.subTest(observed=observed), self.assertRaises(replay.OfficialResultClockPending):
                self.run_ordered(index={RACE: [{'observed_at': observed}]})
            self.lookup.assert_not_called()

    def test_invalid_selection_and_official_source_mismatch_fail_closed(self):
        for changed in (dict(operational_model_changed=True), dict(study_last_day=DAY),
                        dict(state='RESEARCH_ORDERED_MC_ROLLED_BACK')):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'GORICAL_RETAINED_ORDERED_MC_SELECTION'):
                self.run_ordered(review=dict(self.selection, **changed))
        mismatched = dict(self.result, source_original_evidence_sha256='a' * 64)
        held, _ = self.run_ordered(result=mismatched)
        self.assertEqual((held['eligible_originals'], held['scored']), (1, 0))
        self.assertEqual(held['holds'], {'official_original_mismatch': 1})

    def test_adaptive_or_incompatible_forecast_is_only_usable_when_rollback_uses_its_original_law(self):
        self.payload['forecast']['config']['tolerance'] = 0.05
        held, _ = self.run_ordered()
        self.assertEqual(held['holds'], {'selected_law_held': 1})
        self.lookup.assert_not_called()
        rollback = dict(self.selection, state='RESEARCH_ORDERED_MC_ROLLED_BACK', selected_law='current')
        reverted, _ = self.run_ordered(review=rollback)
        self.assertEqual((reverted['eligible_originals'], reverted['scored']), (1, 1))
        self.assertEqual(reverted['selected_scores'], reverted['current_scores'])
