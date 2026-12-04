from datetime import datetime, timezone
from hashlib import sha256
from itertools import permutations
import json
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import line_hold_outcomes as outcomes
from race_ai.gorical import line_hold_replay as replay
from race_ai.gorical.model import MODEL_VERSION
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1.policy import digest


DAY = '2026-11-30'
CUTOFF = '2026-11-30T12:00:00+09:00'
T15 = '2026-11-30T11:45:00+09:00'
RACE = '202611303501'
RUN, SOURCE_RUN = '47259844525', '46306580255'
HEAD, RESULT, INDEX = 'a' * 40, 'b' * 40, 'c' * 40
AT = datetime(2026, 12, 4, 3, 35, tzinfo=timezone.utc)
SEALED = b'test-cipher'


def evidence():
    cars = '1234567'
    forecast = dict(
        race_id=RACE, cutoff_at=CUTOFF, inputs_as_of=T15, model_version=MODEL_VERSION,
        seed=seed_for(RACE), input_sha256='1' * 64, training_sha256='2' * 64,
        marginals=dict.fromkeys(cars, {}),
        coverage={'line_source': 'unknown_no_assumed_team'},
        simulation={'trials': 1000},
        exacta={'-'.join(ticket): 1 / 42 for ticket in permutations(cars, 2)},
        trifecta={'-'.join(ticket): 1 / 210 for ticket in permutations(cars, 3)},
        phases={'GOAL': {'leader': dict.fromkeys(cars, 1 / 7)}},
    )
    case = dict(race_id=RACE, cutoff_at=CUTOFF, inputs_as_of=T15, line_status='MISSING',
                source_sha256='3' * 64, target_input_sha256='4' * 64,
                forecast_input_sha256='1' * 64, training_sha256='2' * 64,
                source_proof={'capture_run_id': SOURCE_RUN, 'store_sha': 'd' * 40,
                              'readback_at': '2026-11-30T08:00:00+09:00',
                              **{key: '5' * 64 for key in replay._SOURCE_PROOF_FIELDS if key.endswith('sha256')}},
                prior_history={'strict_races': 3}, forecast=forecast)
    binding = dict(day_jst=DAY, index_commit=INDEX, source_run_id=SOURCE_RUN, model_version=MODEL_VERSION,
                   cases=[{key: value for key, value in case.items() if key != 'forecast'}])
    report = dict(schema=replay.SCHEMA, scope=replay.SCOPE, day_jst=DAY, index_commit=INDEX,
                  source_run_id=SOURCE_RUN, state='REPLAYED_OFFICIAL_LINE_HOLD_INPUTS',
                  source_cards_verified=1, source_cards_held=0, source_registry_held=0,
                  replayed_races=1, forecast_holds=0, source_cards_by_line_status={'MISSING': 1, 'CONTESTED': 0},
                  replayed_by_line_status={'MISSING': 1, 'CONTESTED': 0}, prior_history_races=3,
                  replayed_races_with_prior_history=1, target_result_reads=0, provider_source_requests=0,
                  prospective_forecasts=0, input_binding_sha256=digest(binding))
    bundle = dict(report=dict(report, evidence_sha256=digest(report),
                              metrics_cipher_sha256=sha256(SEALED).hexdigest()),
                  members={'metrics.sealed.json': SEALED}, run_id=int(RUN), commit=HEAD,
                  completed_at=datetime(2026, 12, 4, 3, 34, tzinfo=timezone.utc),
                  started_at=datetime(2026, 12, 4, 3, 32, tzinfo=timezone.utc),
                  archive_sha256='7' * 64, artifact_id=123)
    return bundle, dict(report, cases=[case])


class LineHoldOutcomesTests(unittest.TestCase):
    def invoke(self, bundle, private, *, expected_match=True, run_override=None, zip_failure=None,
               seal_at='2026-12-04T03:33:00Z', displayed_cutoff=CUTOFF, **overrides):
        self.client = Mock()
        run = dict(status='completed', conclusion='success', head_sha=HEAD)
        run.update(run_override or {})
        self.client.read_run_bundle.return_value = {
            'producer': {'run': run, 'artifact': {'created_at': '2026-12-04T03:33:10Z'}}
        }
        self.result_reader = Mock(return_value=(RESULT, {
            'results': ('8' * 64, {}), 'rosters': ('9' * 64, {}),
        }))
        order = (1, 2, 3) if expected_match else None
        self.result_matcher = Mock(return_value=('matched' if expected_match else 'roster_unverified', order))
        with (patch.object(outcomes.archive, '_cmd', return_value=(0, '')),
              patch.object(outcomes.origin, '_bundle', return_value=bundle,
                           side_effect=zip_failure),
              patch.object(outcomes.codec, '_checked_cipher',
                           return_value={'observed_at': seal_at}),
              patch.object(outcomes, 'check_score_metrics'),
              patch.object(outcomes, 'open_score_metrics', return_value=private),
              patch.object(outcomes, '_published_results_at', self.result_reader),
              patch.object(outcomes.public_scores, '_index_results', return_value=({}, AT)),
              patch.object(outcomes.public_scores, '_index_roster',
                           return_value={RACE: {'published_cutoff_at': displayed_cutoff}}),
              patch.object(outcomes.public_scores, '_result', self.result_matcher)):
            return outcomes.evaluate('.', DAY, replay_run_id=RUN, replay_attempt=1,
                                     replay_code_sha=HEAD, result_commit=RESULT,
                                     private_pem=b'fixture', client=self.client, now=AT, **overrides)

    def test_joins_only_bound_retrospective_replay_and_keeps_scores_private(self):
        public, detail = self.invoke(*evidence())
        self.assertEqual((public['cohort_forecasts'], public['scored_races']), (1, 1))
        self.assertEqual((public['prospective_forecasts'], public['official_originals']), (0, 0))
        self.assertEqual(public['result_states']['matched'], 1)
        self.assertEqual(detail['scores']['trifecta']['races'], 1)
        self.assertNotIn(RACE, json.dumps(public))
        self.assertNotIn('log_loss', json.dumps(public))
        self.assertEqual(self.client.read_run_bundle.call_args.kwargs['attempt'], 1)
        self.assertTrue(self.client.read_run_bundle.call_args.kwargs['producer_only'])
        self.result_reader.assert_called_once_with('.', DAY, RESULT)
        self.assertEqual(self.result_matcher.call_args.args[1],
                         {'cutoff_at': CUTOFF, 'starter_cars': list(range(1, 8))})
        self.assertFalse(self.result_matcher.call_args.kwargs['allow_distinct_cutoffs'])

    def test_a_replay_scope_or_forecast_error_stops_before_result_access(self):
        for mutation in ('clock', 'duplicate', 'support', 'cipher', 'private_prefix', 'hash', 'late_run', 'zip'):
            with self.subTest(mutation=mutation):
                bundle, private = evidence()
                overrides = {}
                case = private['cases'][0]
                if mutation == 'clock':
                    case['source_proof']['readback_at'] = CUTOFF
                elif mutation == 'duplicate':
                    private['cases'].append(case)
                elif mutation == 'support':
                    case['forecast']['trifecta'].pop('1-2-3')
                elif mutation == 'cipher':
                    bundle['members']['metrics.sealed.json'] = b'corrupt'
                elif mutation == 'private_prefix':
                    private['source_run_id'] = '123'
                elif mutation == 'hash':
                    private['cases'][0]['forecast_input_sha256'] = 'f' * 64
                elif mutation == 'late_run':
                    overrides['run_override'] = {'conclusion': 'failure'}
                else:
                    overrides['zip_failure'] = ValueError('ARTIFACT_EXACT_REPORT_MEMBER_REQUIRED')
                with self.assertRaises(ValueError):
                    self.invoke(bundle, private, **overrides)
                self.result_reader.assert_not_called()

    def test_unverified_roster_is_a_hold_without_private_scores(self):
        public, detail = self.invoke(*evidence(), expected_match=False)
        self.assertEqual(public['scored_races'], 0)
        self.assertEqual(public['result_states']['roster_unverified'], 1)
        self.assertEqual(detail['scores'], {})

    def test_upload_clock_accepts_same_second_but_rejects_next_second(self):
        args = evidence()
        self.assertEqual(self.invoke(*args, seal_at='2026-12-04T03:33:10.123Z')[0]['scored_races'], 1)
        with self.assertRaisesRegex(ValueError, 'REPLAY_SEAL_CLOCK'):
            self.invoke(*args, seal_at='2026-12-04T03:33:11Z')
        self.result_reader.assert_not_called()

    def test_research_mode_records_matches_after_both_cutoffs(self):
        public, _ = self.invoke(*evidence(), cutoff_policy='AFTER_BOTH_CUTOFFS',
                                displayed_cutoff='2026-11-30T11:58:00+09:00')
        self.assertEqual(public['cutoff_policy'], 'AFTER_BOTH_CUTOFFS')
        self.assertEqual(public['distinct_cutoff_scored'], 1)
        self.assertTrue(self.result_matcher.call_args.kwargs['allow_distinct_cutoffs'])
        self.assertEqual((public['official_originals'], public['prospective_forecasts']), (0, 0))
