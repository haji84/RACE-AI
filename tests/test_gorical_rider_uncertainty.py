from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from race_ai.gorical.model import SimulationConfig, predict


T15 = '2026-11-27T04:45:00+00:00'
CONFIG = SimulationConfig(trials=160, max_trials=160)


def _card():
    return dict(race_id='202611272801', cutoff_at='2026-11-27T05:00:00+00:00',
                inputs_as_of=T15, context={'venue': '28'},
                entrants=[dict(number=car, rider_id=f'official:{car:06d}') for car in range(1, 8)])


def _history(day, rider, available):
    return dict(race_id=f"{day.replace('-', '')}55{rider:02d}", activity_day=day, available_at=available,
                entrants=[dict(number=car, rider_id=f'official:{car if car == rider else car + 200:06d}')
                          for car in range(1, 8)], finish=list(range(1, 8)))


class RiderUncertaintyTests(TestCase):
    def test_uses_only_admitted_history_to_adjust_uncertainty_before_motion(self):
        history = [_history('2026-11-26', 1, '2026-11-26T08:00:00+00:00'),
                   _history('2026-11-26', 2, T15)]
        current = predict(_card(), history, seed=611, config=CONFIG)
        research = predict(_card(), history, seed=611, config=CONFIG, _history_uncertainty_scales=(1.25, .75))
        self.assertNotEqual(research['schema'], current['schema'])
        self.assertNotEqual(research['input_sha256'], current['input_sha256'])
        self.assertEqual(research['training_sha256'], current['training_sha256'])
        self.assertEqual(research['coverage']['riders_with_history'], 1)
        for car, state in current['rider_state'].items():
            expected = .75 if car == '1' else 1.25
            changed = research['rider_state'][car]
            self.assertAlmostEqual(changed['uncertainty'], state['uncertainty'] * expected)
            self.assertEqual({k: v for k, v in state.items() if k != 'uncertainty'},
                             {k: v for k, v in changed.items() if k != 'uncertainty'})
        self.assertNotEqual(research['trifecta'], current['trifecta'])
        self.assertAlmostEqual(sum(research['trifecta'].values()), 1)

    def test_neutral_research_reproduces_normal_simulation(self):
        baseline = predict(_card(), [], seed=611, config=CONFIG)
        neutral = predict(_card(), [], seed=611, config=CONFIG, _history_uncertainty_scales=(1., 1.))
        for field in ('trifecta', 'exacta', 'rider_state', 'order'):
            self.assertEqual(neutral[field], baseline[field])

    def test_research_rejects_unbound_clock_profile_or_other_perturbation(self):
        for profile in ((True, 1.), (1.8, 1.), (1.,)):
            with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_UNCERTAINTY_PROFILE'):
                predict(_card(), [], seed=611, config=CONFIG, _history_uncertainty_scales=profile)
        with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_UNCERTAINTY_TARGET'):
            predict(dict(_card(), inputs_as_of='2026-11-27T04:45:01+00:00'), [], seed=611,
                    config=CONFIG, _history_uncertainty_scales=(.75, 1.))
        with self.assertRaisesRegex(ValueError, 'GORICAL_RIDER_UNCERTAINTY_FIXED_RESEARCH'):
            predict(_card(), [], seed=611, config=CONFIG, _history_uncertainty_scales=(1., .75),
                    _venue_transition_mode='elapsed')


class RiderUncertaintyStudyTests(TestCase):
    def test_registration_keeps_old_exclusions_and_fixes_chronological_groups(self):
        from race_ai.gorical import rider_uncertainty_replay as study

        registered, seal, old = study._registration(Path('.'), study._PIN)
        self.assertEqual(registered['fit_minimum_pairs'], 60)
        self.assertEqual(registered['holdout_day'], '2026-11-27')
        self.assertEqual(sum(row['registered'] for row in registered['days'].values()), 138)
        self.assertEqual(sum(row['preserved_excluded'] for row in registered['days'].values()), 7)
        self.assertEqual(len(old['2026-11-26']['excluded_race_id_sha256']), 2)
        self.assertEqual(seal, '4c2062a42dc8d6dd6df5ef86e04bbf2ba78eadbea21c2cb012ea9b2b80dd168a')

    def test_result_revision_at_freeze_is_not_a_fit_label(self):
        from race_ai.gorical.rider_uncertainty_replay import _before
        from research.chatgpt_dt_r1.policy import clock

        early = dict(observed_at='2026-11-26T14:59:59+00:00')
        equal = dict(observed_at='2026-11-26T15:00:00+00:00')
        late = dict(observed_at='2026-11-26T15:00:01+00:00')
        self.assertEqual(_before([early, equal, late], clock('2026-11-27T00:00:00+09:00')), [early])

    def test_profile_selection_requires_group_support_and_preserves_neutral_ties(self):
        from race_ai.gorical.rider_uncertainty_replay import _PROFILES, _choose_profiles

        losses = {pair: 5. for profiles in _PROFILES.values() for pair in profiles}
        losses[(.75, .75)], losses[(1.25, 1.)] = 4.8, 4.6
        chosen = _choose_profiles(losses, {(0, 'races'): 10, (0, 'starts'): 40,
                                           (1, 'races'): 2, (1, 'starts'): 9})
        self.assertEqual(chosen, {'global_fit': (.75, .75), 'support_fit': (1.25, 1.)})
        held = _choose_profiles(losses, {(0, 'races'): 9, (0, 'starts'): 40})
        self.assertEqual(held, {'global_fit': (.75, .75), 'support_fit': (1., 1.)})
        tied = _choose_profiles(dict.fromkeys(losses, 4.), {(0, 'races'): 19, (0, 'starts'): 100})
        self.assertEqual(tied, {'global_fit': (1., 1.), 'support_fit': (1., 1.)})

    def test_historical_fit_finishes_before_frozen_holdout_opens_any_results(self):
        from race_ai.gorical import rider_uncertainty_replay as study

        plan, seal, old = study._registration(Path('.'), study._PIN)
        law = predict(_card(), [], seed=611, config=CONFIG)
        opened = []

        def forecasts(store, selected, profiles, *unused):
            opened.append(('forecasts', store.day))
            return [('sample', _card(), dict.fromkeys(profiles, law))], Counter(paired=0), 'a' * 64

        def results(store, reader, cases, selected, coverage, boundary):
            opened.append(('results', store.day))
            self.assertEqual(boundary, study._RESULT_BEFORE if store.day == study._HOLDOUT else study._FIT_BEFORE)
            coverage['paired'] += 1
            yield 'sample', cases[0][2], list(range(1, 8)), 'b' * 64

        with ExitStack() as stack:
            for target, args, options in (
                (study.records, ('RecordStore',), dict(side_effect=lambda repo, day, **kwargs: SimpleNamespace(day=day))),
                (study.records, ('fetch_partial_head',), {}),
                (study, ('OfficialHistory',), {}),
                (study, ('GitHubEvidenceClient',), {}),
                (study, ('_registration',), dict(return_value=(plan, seal, old))),
                (study, ('_targets',), dict(return_value={})),
                (study, ('_forecast_day',), dict(side_effect=forecasts)),
                (study, ('_paired_results',), dict(side_effect=results)),
            ):
                stack.enter_context(patch.object(target, *args, **options))
            stack.enter_context(patch.object(study.VenueStore, 'load'))
            report, metrics = study.run_rider_uncertainty_replay(Path('.'), study._PIN, b'fixture')

        ordered_fit = study._DAYS[:-1]
        self.assertEqual(opened, ([('forecasts', day) for day in ordered_fit] +
                                  [('results', day) for day in ordered_fit] +
                                  [('forecasts', study._HOLDOUT), ('results', study._HOLDOUT)]))
        self.assertEqual(report['fit_pairs'], len(ordered_fit))
        self.assertEqual(report['state'], 'HOLD_INSUFFICIENT_FIT')
        self.assertEqual(report['independent_future_races'], 0)
        self.assertEqual(report['holdout_metric_directions'], {})
        self.assertEqual(metrics['fit']['chosen'], dict(global_fit=[1., 1.], support_fit=[1., 1.]))
        self.assertNotIn('holdout', report)
