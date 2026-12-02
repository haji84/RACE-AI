import json
import unittest

from research.chatgpt_dt_r1.policy import digest

from race_ai.gorical.error_hypotheses import forecast_groups, summarize_error_hypotheses


def forecast(size=7, *, history=7, dated=7, context=(), line='supplied_lines'):
    roster = [str(car) for car in range(1, size + 1)]
    return dict(
        race_id='private-race-id', marginals={car: {'win': .112233} for car in roster},
        coverage=dict(riders_with_history=history, context_present=list(context), line_source=line),
        rider_state={car: dict(last_race_days=3.75 if index < dated else None, name='private-rider')
                     for index, car in enumerate(roster)},
        trifecta={'private-ticket': .889},
    )


class GoricalErrorHypothesesTests(unittest.TestCase):
    def test_aggregate_observed_hits_misses_and_timings(self):
        full = forecast_groups(forecast(context=['venue', 'wind_mps']))
        partial = forecast_groups(forecast(9, history=4, dated=2, line='supplied_hypotheses'))
        no_history = forecast_groups(forecast(9, history=0, dated=0, line='unknown_no_assumed_team'))
        self.assertEqual(full, dict(active_field=7, history='complete', dated_activity='complete',
                                    weather='present', line='supplied'))
        self.assertEqual(partial, dict(active_field=9, history='partial', dated_activity='partial',
                                       weather='absent', line='hypotheses'))
        rows = [
            (full, dict(trifecta={'hit4': 0}, back_leader={'hit1': 1}), ([(-.75, True), (1.5, False)], None)),
            (partial, dict(trifecta={'hit4': 1}, back_leader={'hit1': 0}), (None, 'official_timing_binding_held')),
            (no_history, dict(trifecta={'hit4': 0}), None),
        ]
        report = summarize_error_hypotheses('2026-12-02', 'a' * 64,
            {'verified_originals': 4, 'held_verified_originals': 1},
            {'official_result_unavailable': 1, 'private-hold': 5}, iter(rows))
        self.assertEqual(report['scored_trifectas'], 3)
        self.assertEqual(report['scoring_evaluation_sha256'], 'a' * 64)
        self.assertEqual(report['evidence_sha256'], digest({key: value for key, value in report.items()
                                                          if key != 'evidence_sha256'}))
        categories = report['categories']
        self.assertEqual(set(categories), {'ability', 'day_condition', 'tactics', 'line', 'physics', 'observation_error'})
        self.assertEqual(categories['ability']['history']['complete'], dict(races=1, top4_misses=1))
        self.assertEqual(categories['ability']['history']['none'], dict(races=1, top4_misses=1))
        self.assertEqual(categories['day_condition']['dated_activity']['partial'], dict(races=1, top4_misses=0))
        self.assertEqual(categories['day_condition']['weather']['absent'], dict(races=2, top4_misses=1))
        self.assertEqual(categories['line']['line_membership']['unknown'], dict(races=1, top4_misses=1))
        self.assertEqual(categories['tactics']['official_final_back']['match'], dict(races=1, top4_misses=1))
        self.assertEqual(categories['tactics']['official_final_back']['miss'], dict(races=1, top4_misses=0))
        self.assertEqual(categories['tactics']['official_final_back']['unobserved'], dict(races=1, top4_misses=1))
        physics = categories['physics']
        self.assertEqual(physics['official_half_lap']['held'], dict(races=1, top4_misses=0))
        self.assertEqual(physics['matched_rider_starts'], 2)
        self.assertEqual(physics['mean_absolute_error_seconds'], 1.125)
        self.assertEqual(categories['observation_error']['holds']['official_result_unavailable'], 1)
        self.assertNotIn('private-', json.dumps(report, allow_nan=False))

    def test_missing_and_malformed_metadata_remains_unknown(self):
        malformed = forecast(history=True, context=[{}], line=['private-label'])
        malformed['rider_state']['1']['last_race_days'] = float('nan')
        expected = dict(active_field=7, history='unknown', dated_activity='unknown', weather='unknown', line='unknown')
        self.assertEqual(forecast_groups(malformed), expected)
        self.assertEqual(forecast_groups({'marginals': malformed['marginals']}), expected)
        self.assertEqual(forecast_groups(None), dict(expected, active_field=None))
        self.assertEqual(forecast_groups({'marginals': {'10': {}}}), dict(expected, active_field=None))
        unsafe = {key: 'private-label' for key in expected}
        report = summarize_error_hypotheses('2026-12-02', 'b' * 64, {}, {}, [
            (unsafe, {'trifecta': {'hit4': 0}, 'back_leader': {'hit1': 'private-label'}},
             ([(float('inf'), True)], None)),
        ])
        self.assertEqual(report['categories']['physics']['official_half_lap']['held'], dict(races=1, top4_misses=1))
        self.assertNotIn('private-label', json.dumps(report, allow_nan=False))

    def test_empty_day_holds_have_no_scored_misses(self):
        report = summarize_error_hypotheses('2026-12-02', 'c' * 64, {'held_verified_originals': 2},
                                             {'official_revision_mismatch': 2}, [])
        self.assertEqual(report['scored_trifectas'], 0)
        self.assertIsNone(report['categories']['physics']['mean_absolute_error_seconds'])
        self.assertEqual(report['categories']['tactics']['official_final_back']['miss'], dict(races=0, top4_misses=0))
        self.assertEqual(report['categories']['observation_error']['holds']['official_revision_mismatch'], 2)

    def test_half_lap_observations_cannot_exceed_the_authenticated_field(self):
        groups = forecast_groups(forecast())
        report = summarize_error_hypotheses('2026-12-02', 'd' * 64, {}, {}, [
            (groups, {'trifecta': {'hit4': 0}}, ([(.5, True)] * 8, None)),
        ])
        physics = report['categories']['physics']
        self.assertEqual(physics['official_half_lap']['held'], dict(races=1, top4_misses=1))
        self.assertEqual(physics['matched_rider_starts'], 0)
