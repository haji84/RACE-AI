from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import permutations
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from race_ai import keirin_whole_shortlist_confidence as subject
from scripts import keirin_publish_whole_shortlist_confidence as publisher


def example(day, *, index=1, venue=23, model='a', revision='a' * 64,
            picks=((1, 2, 3), (2, 3, 1)), weather='UNKNOWN'):
    cutoff = f'{day}T11:00:00+09:00'
    selection = subject.Selection(
        f"{day.replace('-', '')}{venue:02}{index:02}", model, 'official', revision,
        f'{day}T09:00:00+09:00', cutoff, picks,
    )
    context = subject.race_context(selection, weather=weather)
    return selection, context


class WholeShortlistTests(unittest.TestCase):
    def test_complete_joint_sum_counts_tied_atom_and_duplicate_ticket_once(self):
        outcomes = {(order,): .15 for order in permutations((1, 2, 3))}
        outcomes[((1, 2, 3), (1, 3, 2))] = .10
        picks = [(1, 2, 3), (1, 2, 3), (1, 3, 2)]
        self.assertAlmostEqual(subject.joint_hit_probability(picks, (1, 2, 3), outcomes), .4)
        self.assertTrue(subject.official_hit(picks, [(1, 2, 3), (1, 3, 2)]))
        self.assertFalse(subject.official_hit(picks, [(2, 1, 3)]))
        incomplete = dict(outcomes)
        del incomplete[((3, 2, 1),)]
        incomplete[((1, 2, 3),)] += .15
        with self.assertRaises(ValueError):
            subject.joint_hit_probability(picks, (1, 2, 3), incomplete)

    def test_eligible_joint_path_keeps_exact_union_mass_through_independent_validation(self):
        def law(selection):
            masses = {(order,): .15 for order in permutations((1, 2, 3))}
            masses[((1, 2, 3), (2, 3, 1))] = .10
            return subject.CalibratedJoint(selection.race_id, selection.model, selection.policy,
                                           selection.revision, selection.selected_at, (1, 2, 3), tuple(masses.items()))

        target = date(2026, 12, 6)
        historical = []
        for offset in range(10, 0, -1):
            day = (target - timedelta(days=offset)).isoformat()
            for index in range(1, 13):
                selection, context = example(day, index=index)
                winners = ((2, 3, 1),) if index <= 5 else ((3, 2, 1),)
                historical.append(subject.Observation(selection, context, f'{day}T11:40:00+09:00',
                                                       winners, joint=law(selection)))
        today, context = example(target.isoformat())
        band = subject.assess(today, context, subject.fit(historical, day=target.isoformat()), joint=law(today))
        self.assertEqual(band['state'], 'GRADED')
        self.assertAlmostEqual(band['probability'], .40)
        self.assertEqual(band['validation']['probability_basis'], 'CALIBRATED_JOINT')

    def test_scenario_and_snapshot_context_features_can_be_used_without_rank_probabilities(self):
        day = '2026-12-06'
        selection, _ = example(day)
        snap = {
            'competition': 'A1_A2', 'round_stage': '準決勝',
            'line_groups': [[1, 2], [3]],
            'riders': [{'car': 1, 'style': 'NIGE', 'competition_points': 82},
                       {'car': 2, 'style': 'MARK', 'competition_points': 81},
                       {'car': 3, 'style': 'SASHI', 'competition_points': 90}],
        }
        features = dict(subject.race_context(selection, snapshot=snap, starters=[1, 2, 3], weather='RAIN'))
        self.assertEqual(features['venue'], '23')
        self.assertEqual(features['field'], '3')
        self.assertEqual(features['competition'], 'A1_A2')
        self.assertEqual(features['weather'], 'RAIN')
        self.assertEqual(features['lines'], '2/2/1')
        self.assertEqual(features['possible_leaders'], '2')

    def test_a_shared_whole_list_rate_does_not_give_a_race_specific_probability(self):
        target = date(2026, 12, 6)
        examples = []
        for offset in range(10, 0, -1):
            day = (target - timedelta(days=offset)).isoformat()
            for index in range(1, 13):
                selection, context = example(day, index=index)
                # Hits are on the second choice. The top choice is always wrong.
                winner = (2, 3, 1) if index <= 5 else (3, 2, 1)
                examples.append(subject.Observation(selection, context, f'{day}T12:00:00+09:00', (winner,)))
        today, context = example(target.isoformat())
        fitted = subject.fit(examples, day=target.isoformat())
        grade = subject.assess(today, context, fitted)
        self.assertEqual((grade['state'], grade['grade'], grade['probability']),
                         ('EVIDENCE_LIMITED_RACE_CONTEXT', 'LOW', None))
        self.assertEqual((grade['validation']['hits'], grade['validation']['n']), (20, 48))
        one_pick, one_context = example(target.isoformat(), picks=((1, 2, 3),))
        one_point = subject.assess(one_pick, one_context, fitted)
        self.assertEqual((one_point['grade'], one_point['probability']), ('LOW', None))
        new_version, new_context = example(target.isoformat(), revision='b' * 64)
        new_grade = subject.assess(new_version, new_context, fitted)
        self.assertEqual((new_grade['grade'], new_grade['probability']), ('LOW', None))
        cheating = [subject.Observation(obs.selection, obs.context, target.isoformat() + 'T09:00:00+09:00', obs.winners)
                    for obs in examples]
        self.assertEqual(subject.assess(today, context, subject.fit(cheating, day=target.isoformat()))['state'],
                         'EVIDENCE_LIMITED_INSUFFICIENT')

    def test_sparse_independent_evidence_accumulates_across_verified_learning_updates(self):
        target = date(2026, 12, 6)
        observations = []
        for offset in range(21, 0, -1):
            day = (target - timedelta(days=offset)).isoformat()
            for index in range(1, 5):
                venue = 23 if index <= 2 else 61
                selection, context = example(day, index=index, venue=venue, model='gorical', revision=f'{offset:064x}')
                selection = replace(selection, policy='gorical-verified-shortlist', calibration_revision='c' * 64)
                winner = (2, 3, 1) if index == 3 or (index == 1 and offset % 5) else (3, 2, 1)
                observations.append(subject.Observation(selection, context, f'{day}T12:00:00+09:00', (winner,)))
        upcoming, context = example(target.isoformat(), venue=61, model='gorical', revision='e' * 64)
        upcoming = replace(upcoming, policy='gorical-verified-shortlist', calibration_revision='c' * 64)
        fit = subject.fit(observations, day=target.isoformat())
        rating = subject.assess(upcoming, context, fit)
        self.assertEqual(rating['state'], 'GRADED')
        self.assertEqual(rating['validation']['n'], 44)
        self.assertAlmostEqual(rating['probability'], .50)
        self.assertEqual(rating['validation']['probability_basis'], 'RACE_CONTEXT_VALIDATED')
        other = replace(upcoming, race_id=upcoming.race_id[:8] + '23' + upcoming.race_id[-2:])
        self.assertAlmostEqual(subject.assess(other, subject.race_context(other), fit)['probability'], .40)
        for changed in (replace(upcoming, calibration_revision=''), replace(upcoming, calibration_revision='d' * 64),
                        replace(upcoming, tickets=((1, 2, 3),))):
            self.assertIsNone(subject.assess(changed, context, fit)['probability'])
        without_past_days = [obs for obs in observations if obs.selection.race_day >= target-timedelta(days=10)]
        self.assertIsNone(subject.assess(upcoming, context, subject.fit(without_past_days, day=target.isoformat()))['probability'])
        later_outcomes = [replace(obs, result_at=target.isoformat()+'T15:00:00+09:00') for obs in observations]
        self.assertIsNone(subject.assess(upcoming, context, subject.fit(later_outcomes, day=target.isoformat()))['probability'])
        frozen = subject.freeze_row(upcoming, rating, target.isoformat()+'T10:00:00+09:00')
        self.assertEqual(frozen['revision'], 'e' * 64)
        self.assertEqual(subject.from_frozen(frozen).calibration_revision, 'c' * 64)

        # Swapping the held-out venue outcomes keeps the same actual hit count
        # but removes the context model's advantage over the shared rate.
        validate_from = target - timedelta(days=11)
        reversed_context = [replace(obs, context=subject.race_context(replace(
            obs.selection, race_id=obs.selection.race_id[:8] +
            ('61' if obs.selection.race_id[8:10] == '23' else '23') + obs.selection.race_id[-2:])))
            if obs.selection.race_day >= validate_from else obs for obs in observations]
        weak = subject.assess(upcoming, context, subject.fit(reversed_context, day=target.isoformat()))
        self.assertEqual((weak['state'], weak['probability']), ('EVIDENCE_LIMITED_RACE_CONTEXT', None))
        self.assertEqual(weak['validation']['hits'], rating['validation']['hits'])

    def test_freeze_is_compare_and_append_only_before_cutoff(self):
        selection, _ = example('2026-12-06')
        candidate = subject.freeze_row(selection, subject.conservative_low(), '2026-12-06T10:00:00+09:00')
        self.assertEqual(subject.append_frozen([], [candidate]), [candidate])
        replacement = dict(candidate, tickets=[[3, 2, 1]])
        self.assertEqual(subject.append_frozen([candidate], [replacement]), [candidate])
        self.assertEqual(subject.append_frozen([candidate], [dict(candidate, frozen_at='2026-12-06T10:59:00+09:00')]), [candidate])
        legacy = dict(candidate, state='HOLD_CALIBRATION_INSUFFICIENT', grade=None)
        self.assertEqual(subject.append_frozen([legacy], [candidate]), [legacy])
        with self.assertRaises(ValueError):
            subject.freeze_row(selection, subject.conservative_low(), selection.cutoff_at)

    def test_ongoing_accuracy_and_same_information_comparison_count_each_race_once(self):
        selection, context = example('2026-12-06')
        alternative, alternative_context = example('2026-12-06', model='b', picks=((3, 1, 2), (3, 2, 1)))
        winners = ((1, 2, 3), (2, 3, 1))
        observed = '2026-12-06T11:20:00+09:00'
        actual = [subject.Observation(selection, context, observed, winners, 'a' * 64),
                  subject.Observation(alternative, alternative_context, observed, winners, 'a' * 64)]
        frozen_at = '2026-12-06T10:00:00+09:00'
        rows = [subject.freeze_row(case.selection, subject.conservative_low(), frozen_at) for case in actual]
        report = subject.score_frozen(rows, actual)
        self.assertEqual([row['hits'] for row in report['groups']], [1, 0])
        self.assertEqual([row['grade'] for row in report['groups']], ['LOW', 'LOW'])
        self.assertEqual([row['evidence_limited'] for row in report['groups']], [1, 1])
        self.assertEqual(report['paired'][0]['n'], 1)
        self.assertEqual(report['paired'][0]['hits'], [1, 0])


class ProtectedPublishTests(unittest.TestCase):
    def test_history_work_is_bounded_without_dropping_models_from_a_selected_race(self):
        day = '2026-12-05'
        scope = {}
        for venue in (23, 26, 61):
            for race_number in range(1, 13):
                left, _ = example(day, index=race_number, venue=venue)
                right, _ = example(day, index=race_number, venue=venue, model='b')
                scope[left.race_id] = [(left, left.selected_at, ()), (right, right.selected_at, ())]
        fixed = publisher._history_scope({day: scope})[day]
        self.assertEqual(len(fixed), 24)
        self.assertEqual(fixed, publisher._history_scope({day: dict(reversed(tuple(scope.items())))})[day])
        self.assertTrue(all(offers == scope[race_id] for race_id, offers in fixed.items()))

    def test_history_work_reuses_older_days_under_the_same_total_race_budget(self):
        calendar = {}
        for offset in range(21, 0, -1):
            day = (date(2026, 12, 6)-timedelta(days=offset)).isoformat()
            offers = {}
            for venue in (23, 26):
                for index in range(1, 13):
                    selection, _ = example(day, index=index, venue=venue)
                    offers[selection.race_id] = [(selection, selection.selected_at, ())]
            calendar[day] = offers
        chosen = publisher._history_scope(calendar)
        self.assertEqual(len(chosen), 21)
        self.assertEqual(sum(map(len, chosen.values())), 240)
        self.assertLessEqual(max(map(len, chosen.values()))-min(map(len, chosen.values())), 1)

    def test_history_reserves_track_coverage_under_a_dense_common_model(self):
        calendar = {}
        for offset in range(1, 29):
            day = (date(2026, 12, 6)-timedelta(days=offset)).isoformat()
            offers = {}
            for venue in range(21, 28):
                for index in range(1, 13):
                    common, _ = example(day, index=index, venue=venue)
                    rows = [(common, common.selected_at, ())]
                    if offset % 2 == 0 and venue == 21 and index <= 6:
                        rare = replace(common, model='dt-r1')
                        rows.append((rare, rare.selected_at, ()))
                    offers[common.race_id] = rows
            calendar[day] = offers
        scope = publisher._history_scope(calendar, {publisher._comparison_track(common), publisher._comparison_track(rare)})
        sampled = [(day, choice.model) for day, races in scope.items()
                   for rows in races.values() for choice, _, _ in rows]
        self.assertEqual(sum(map(len, scope.values())), 240)
        self.assertGreaterEqual(sum(model == 'dt-r1' for _, model in sampled), subject.MIN_COHORT)
        self.assertGreaterEqual(len({day for day, model in sampled if model == 'dt-r1'}), subject.MIN_COHORT_DAYS)

    def test_legacy_public_slates_require_an_exact_git_receipt_before_cutoff(self):
        day = '2026-12-06'
        selection, _ = example(day)
        backfilled, _ = example(day, index=2)
        changed = replace(selection, tickets=((1, 3, 2),))
        first = f'{day}T09:10:00+09:00'
        second = f'{day}T09:20:00+09:00'
        late = f'{day}T11:01:00+09:00'
        store = SimpleNamespace(run=lambda _args: f'old {first}\nissued {second}\nlate {late}\n'.encode())
        source = {'old': [(changed, first, (1, 2, 3))],
                  'issued': [(selection, first, (1, 2, 3)), (backfilled, late, (1, 2, 3))],
                  'late': [(backfilled, first, (1, 2, 3))]}
        waiting = {row.identity: row for row in (selection, backfilled)}
        with patch.object(publisher, '_offers', side_effect=lambda _store, rev, *_args, **_kw: source[rev]):
            verified = list(publisher._original_publication(store, 'tip', day, 'forecasts', waiting, Counter()))
        self.assertEqual(verified, [(selection, second, (1, 2, 3))])

    def test_legacy_market_slates_cannot_enter_calibration_without_a_frozen_receipt(self):
        day = '2026-12-06'
        ordinary, _ = example(day)
        market = replace(ordinary, policy='official-market')

        def projected(_store, _head, _day, _coverage, *, only):
            return [(row, row.selected_at, ()) for row in (ordinary, market)] if only == 'forecasts' else []

        def originals(_store, _head, _day, _folder, waiting, _coverage):
            return [(row, row.selected_at, ()) for row in waiting.values()]

        with patch.object(publisher, '_read_frozen', return_value=[]), \
                patch.object(publisher, '_offers', side_effect=projected), \
                patch.object(publisher, '_original_publication', side_effect=originals):
            _, history = publisher._day_candidates(None, 'tip', day, Counter(), historical=True)
        self.assertEqual([row for row, _, _ in history[ordinary.race_id]], [ordinary])

    def test_legacy_ordinary_slates_must_match_the_complete_published_prefix(self):
        day = '2026-12-06'
        ranked = tuple(permutations(range(1, 6), 3))
        selection, _ = example(day, revision=publisher._official_revision('a'), picks=ranked[:publisher.public.LIMIT])
        original = {'baseline_sealed_at': selection.selected_at,
                    'baseline': {'A': {'model': publisher._BASELINE['a'], 'ranked_tickets': ranked}}}
        self.assertTrue(publisher._baseline_matches(selection, original, legacy_official=True))
        shorter = replace(selection, tickets=selection.tickets[:-1])
        self.assertFalse(publisher._baseline_matches(shorter, original, legacy_official=True))
        self.assertTrue(publisher._baseline_matches(shorter, original))

    def test_replay_aggregates_previous_receipts_without_writing_grade_or_accuracy(self):
        day = '2026-12-06'
        selection, _ = example(day)
        raw = subject.freeze_row(selection, subject.conservative_low(), f'{day}T10:00:00+09:00')
        deadline = datetime.fromisoformat(selection.cutoff_at)
        source = 'a' * 40
        store = SimpleNamespace(head=lambda: source, fetch=lambda _source: None)
        result = ('b' * 40, {day: [raw]}, [],
                  {selection.identity: (selection, deadline, dict(state='GRADED', grade='LOW'))}, None)
        with patch.object(publisher.public, 'PublicForecastGit', return_value=store), \
                patch.object(publisher, '_read_archive', return_value=result), \
                patch.object(publisher, '_publish_frozen') as freeze, patch.object(publisher, '_publish_audit') as audit:
            report = publisher.run(None, None, b'', day, lambda: deadline, progress=lambda _: None, evidence_only=True)
        freeze.assert_not_called()
        audit.assert_not_called()
        self.assertEqual(report['state'], 'WHOLE_SHORTLIST_READ_ONLY_REPLAY')
        self.assertEqual(report['retrospective_by_model']['a']['frozen_with_probability'], 0)
        self.assertEqual(report['retrospective_by_model']['a']['replayed_with_probability'], 1)

    def test_weather_is_usable_only_from_matching_evidence_available_at_prediction(self):
        day = '2026-12-06'
        selection, _ = example(day)
        sha = 'c' * 64
        fresh = dict(race=dict(original_sha256=sha), readback_completed_at=f'{day}T08:50:00+09:00',
                     observation=dict(observed_at=f'{day}T08:40:00+09:00', rain_1h_mm=0.8))
        late = dict(fresh, readback_completed_at=f'{day}T09:00:00.000001+09:00')
        self.assertIsNone(publisher._weather_asof(selection, [late], sha))
        self.assertIsNone(publisher._weather_asof(selection, [fresh], 'd' * 64))
        self.assertEqual(publisher._weather_asof(selection, [late, fresh], sha), 'RAIN')

    def test_protected_official_result_uses_exact_eleventh_pick_and_multiple_winners(self):
        day = '2026-12-06'
        choices = tuple(permutations(range(1, 6), 3))[:11]
        selection, _ = example(day, revision=publisher._official_revision('a'), picks=choices)
        seen = f'{day}T11:40:00+09:00'
        metadata = {'observed_at': seen}
        store = SimpleNamespace(index={'originals': {selection.race_id: {}},
                                      'results': {selection.race_id: [metadata]}})
        original = {'race_id': selection.race_id, 'baseline_sealed_at': selection.selected_at,
                    'baseline': {'A': {'model': publisher._BASELINE['a'], 'ranked_tickets': choices},
                                 'source_facts_sha256': 'a' * 64},
                    'snapshot': {'as_of': selection.selected_at, 'competition': 'A1_A2',
                                 'riders': [{'car': car, 'style': 'UNKNOWN', 'competition_points': 80}
                                            for car in range(1, 6)]}}
        scored = {'official_result': {'observed_at': seen}}
        end = datetime.fromisoformat(f'{day}T12:00:00+09:00')
        coverage = Counter()
        candidates = {selection.race_id: [(selection, f'{day}T10:00:00+09:00', ())]}
        winners = {choices[10]: 2400, tuple(reversed(choices[10])): 2600}
        official = (datetime.fromisoformat(selection.cutoff_at), True, winners, None, None)
        with patch.object(publisher.records, '_replay_saved_result', return_value=(original, scored, None)), \
                patch.object(publisher.measured, '_result_measurements', return_value=official):
            [observation] = publisher._score_day(store, b'', end, candidates, coverage)
            self.assertEqual(len(observation.selection.tickets), 11)
            self.assertTrue(subject.official_hit(observation.selection.tickets, observation.winners))
            cutoff_candidates = {selection.race_id: [(selection, selection.cutoff_at, ())]}
            self.assertEqual(list(publisher._score_day(store, b'', end, cutoff_candidates, coverage)), [])
        self.assertEqual(coverage['settlement_binding_held'], 1)

    def test_public_rating_requires_a_remote_readback_before_cutoff(self):
        day = '2026-12-06'
        selection, _ = example(day)
        deadline = datetime.fromisoformat(selection.cutoff_at)
        source, pin = 'a' * 40, 'b' * 40

        class Store:
            def __init__(self):
                self.commits = {source: {}}
                self.tip = source

            def head(self):
                return self.tip

            def fetch(self, head):
                assert head in self.commits

            def read_previous(self, head, path):
                return self.commits[head].get(path)

        for expected, readback in ((1, '10:59:59.999999'), (0, '11:00:00')):
            with self.subTest(readback=readback):
                store = Store()
                current = iter(datetime.fromisoformat(f'{day}T{value}+09:00')
                               for value in ('10:20:00', readback))

                def build(_store, parent, path, body):
                    commit = f'{len(store.commits):040x}'
                    raw = json.dumps(body).encode()
                    store.commits[commit] = {**store.commits[parent], path: raw}
                    return commit, raw

                def push(_store, parent, path, commit, raw):
                    self.assertEqual(store.tip, parent)
                    self.assertEqual(store.read_previous(commit, path), raw)
                    store.tip = commit

                with patch.object(publisher.public, '_commit_projection', side_effect=build), \
                        patch.object(publisher.public, '_push_projection', side_effect=push):
                    state = publisher._publish_frozen(store, day, pin, source, {
                        selection.identity: (selection, deadline, subject.conservative_low())
                    }, lambda: next(current))
                self.assertEqual(state['added'], expected)
                self.assertTrue(publisher._read_frozen(store, store.tip, day, locked=True))
                official = publisher._read_frozen(store, store.tip, day)
                self.assertEqual(len(official), expected)
                if expected:
                    self.assertEqual(state['graded'], 0)
                    self.assertEqual(official[0]['verified_at'], f'{day}T{readback}+09:00')
                    self.assertTrue(store.read_previous(official[0]['lock_commit'], publisher._path(day, locked=True)))


if __name__ == '__main__':
    unittest.main()
