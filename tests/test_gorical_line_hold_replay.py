from datetime import timedelta
from subprocess import TimeoutExpired
import json
import unittest
from unittest.mock import Mock, patch

from race_ai import keirin_official_line_hold_evidence as evidence
from race_ai.gorical import line_hold_outcomes as outcomes, line_hold_replay as replay
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.replay import _scores
from research.chatgpt_dt_r1.data import input_digest
from research.chatgpt_dt_r1.policy import clock, digest
from tests.test_keirin_official_line_hold_evidence import CONTESTED, MISMATCH, fixture


PIN, SOURCE_RUN = 'a' * 40, '47222093506'


class LineHoldReplayTests(unittest.TestCase):
    def source(self, reason=MISMATCH):
        args, receipt, observed = fixture(reason)
        stored = evidence.build(args, receipt, reason, now=observed)
        card = evidence.verify(stored, now=observed)
        proof = dict(capture_run_id=SOURCE_RUN, store_sha='b' * 40,
                     readback_at=(observed + timedelta(seconds=3)).isoformat(),
                     producer_zip_sha256='c' * 64, readback_zip_sha256='d' * 64,
                     registry_cipher_sha256='e' * 64, receipt_sha256='f' * 64)
        return card, proof

    def invoke(self, card, proof, *, now=None, held=0, past=(), failure=None):
        day = '2030-01-15'
        official_clock = clock(card['official_cutoff_at']) - timedelta(minutes=15)
        reader = Mock()
        def verify_history(packet):
            return dict(verified=True, independent=True, verifier='fixture',
                        payload_sha256=digest(packet), receipt_sha256='1' * 64)

        reader._arguments_for_target.return_value = dict(history_records=past, history_verifier=verify_history)
        store = Mock(head=PIN, day=day)
        store.index = {'originals': {}}
        cards = {card['race_id']: (card, proof)}
        with (patch.object(replay.records, 'RecordStore', return_value=store) as open_store,
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=(cards, held),
                           side_effect=failure) as restore,
              patch.object(replay, 'OfficialHistory', return_value=reader),
              patch.object(replay, 'predict', wraps=predict) as simulate):
            public, private = replay.run_line_hold_replay(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                config=SimulationConfig(), now=now or official_clock + timedelta(minutes=1))
        open_store.assert_called_once()
        self.assertEqual(open_store.call_args.kwargs['index_commit'], PIN)
        self.assertTrue(open_store.call_args.kwargs['reuse_owner_key'])
        self.assertEqual(restore.call_args.args[:3], (store, SOURCE_RUN, b'fixture'))
        store.read.assert_not_called()
        store.append.assert_not_called()
        reader._latest.assert_not_called()
        return public, private, reader, simulate

    def test_replays_real_parser_line_statuses_at_own_t15_and_only_private_forecast(self):
        for reason, status in ((MISMATCH, 'MISSING'), (CONTESTED, 'CONTESTED')):
            with self.subTest(status=status):
                card, proof = self.source(reason)
                public, private, reader, simulate = self.invoke(card, proof, held=1)
                self.assertEqual(public['state'], 'REPLAYED_OFFICIAL_LINE_HOLD_INPUTS')
                self.assertEqual(public['source_cards_verified'], 1)
                self.assertEqual(public['source_cards_held'], 1)
                self.assertEqual(public['replayed_races'], 1)
                self.assertEqual(public['replayed_by_line_status'][status], 1)
                self.assertEqual(public['forecast_holds'], 0)
                self.assertEqual(public['target_result_reads'], 0)
                self.assertEqual(public['provider_source_requests'], 0)
                self.assertEqual(public['prospective_forecasts'], 0)
                exact = private['cases'][0]
                self.assertEqual(exact['source_proof'], proof)
                self.assertEqual(clock(exact['inputs_as_of']), clock(card['official_cutoff_at']) - timedelta(minutes=15))
                self.assertEqual(exact['forecast']['coverage']['line_source'], 'unknown_no_assumed_team')
                self.assertEqual(exact['forecast']['simulation']['trials'], 1000)
                self.assertNotIn('lines', simulate.call_args.args[0])
                self.assertNotIn('line_hypotheses', simulate.call_args.args[0])
                self.assertEqual(reader._arguments_for_target.call_args.args[1], exact['inputs_as_of'])
                for value in (card['race_id'], card['riders'][0]['registration_id'], 'trifecta', 'forecast"', 'receipt_sha256'):
                    self.assertNotIn(value, json.dumps(public))

    def test_contest_uses_two_equal_weight_layouts_before_reading_same_result(self):
        card, proof = self.source(CONTESTED)
        card['contest_layout'] = [[1, (2, 5), 3], [4, 6, 7]]
        official_clock = clock(card['official_cutoff_at']) - timedelta(minutes=15)
        store = Mock(head=PIN, day='2030-01-15', index={'originals': {}})
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=[], history_verifier=Mock())
        result = 'e' * 40
        digest_source = dict(result_commit=result, result_sha256='d' * 64, roster_sha256='c' * 64,
                             scored_races=1, result_states={'matched': 1})

        def score(repo, day, pin, cases, at, policy, *, paired_forecasts):
            self.assertEqual(simulate.call_count, 2)
            self.assertEqual((day, pin, at, policy), (store.day, result, now, outcomes.AFTER_BOTH_CUTOFFS))
            self.assertEqual(len(cases), 1)
            race, selection, control = cases[0]
            self.assertEqual(race, card['race_id'])
            self.assertEqual(selection['starter_cars'], list(range(1, 8)))
            self.assertEqual(control['seed'], paired_forecasts[race]['seed'])
            scores = _scores(paired_forecasts[race], [1, 2, 3], None)
            return digest_source, [{'state': 'matched', 'challenger_scores': scores}], {'baseline_metrics': 1}

        now = clock(card['official_cutoff_at']) + timedelta(minutes=5)
        with (patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=({card['race_id']: (card, proof)}, 0)),
              patch.object(replay, 'OfficialHistory', return_value=reader),
              patch.object(replay, 'predict', wraps=predict) as simulate,
              patch.object(outcomes, '_score_cases', side_effect=score) as score_cases):
            public, private = replay.run_line_hold_replay(
                '.', store.day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                config=SimulationConfig(), now=now, contest_result_commit=result)
        score_cases.assert_called_once()
        first, second = (call.args for call in simulate.call_args_list)
        self.assertNotIn('line_hypotheses', first[0])
        self.assertEqual(second, (dict(first[0], line_hypotheses=[
            {'lines': [[1, 2, 3], [4, 6, 7], [5]], 'weight': .5},
            {'lines': [[1, 5, 3], [4, 6, 7], [2]], 'weight': .5},
        ]), first[1]))
        self.assertEqual(first[0]['inputs_as_of'], official_clock.isoformat())
        challenger = private['cases'][0]['contest_forecast']
        self.assertEqual(challenger['coverage']['line_source'], 'supplied_hypotheses')
        self.assertEqual(sum(challenger['simulation']['line_hypothesis_trials']), 1000)
        self.assertTrue(all(challenger['simulation']['line_hypothesis_trials']))
        self.assertNotEqual(challenger['trifecta'], private['cases'][0]['forecast']['trifecta'])
        self.assertEqual(public['target_result_reads'], 1)
        self.assertEqual(public['contest_comparison']['paired_races'], 1)
        self.assertEqual(public['contest_comparison']['scored_races'], 1)
        self.assertEqual(public['prospective_forecasts'], 0)
        self.assertIn('trifecta', private['contest_scores']['challenger'])
        for value in ('contest_forecast', card['race_id'], 'trifecta', 'starter_cars'):
            self.assertNotIn(value, json.dumps(public))

    def test_contest_study_reports_held_layout_without_recomputing_other_forecasts(self):
        contested, proof = self.source(CONTESTED)
        missing = dict(contested, race_id='203001159802', line_status='MISSING')
        cards = {card['race_id']: (card, proof) for card in (contested, missing)}
        store = Mock(head=PIN, day='2030-01-15', index={'originals': {}})
        with (patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=(cards, 0)),
              patch.object(replay, 'OfficialHistory'), patch.object(replay, 'predict') as simulate,
              patch.object(outcomes, '_score_cases') as score_cases):
            public, private = replay.run_line_hold_replay(
                '.', store.day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                config=SimulationConfig(), now=clock(contested['official_cutoff_at']), contest_result_commit='e' * 40)
        simulate.assert_not_called()
        score_cases.assert_not_called()
        self.assertEqual(public['source_cards_by_line_status'], {'MISSING': 1, 'CONTESTED': 1})
        self.assertEqual(public['state'], 'HELD_NO_CONTEST_PAIR')
        self.assertEqual(public['contest_comparison']['layout_holds'], 1)
        self.assertEqual(public['contest_comparison']['layout_hold_reasons'], {'NO_VERIFIED_LAYOUT': 1})
        self.assertEqual(public['contest_comparison']['paired_races'], 0)
        self.assertEqual(public['target_result_reads'], 0)
        self.assertEqual(private['cases'], [])

    def test_reports_restored_fragmented_layout_without_assuming_lines(self):
        card, proof = self.source()
        card['historical_fragmented_label_hold'] = True
        public, private, _, simulate = self.invoke(card, proof)
        self.assertEqual(public['historical_fragmented_label_hold_cards'], 1)
        self.assertEqual(private['cases'][0]['forecast']['coverage']['line_source'], 'unknown_no_assumed_team')
        self.assertNotIn('lines', simulate.call_args.args[0])

    def test_holds_source_history_and_prediction_clock_gaps_without_forecasting(self):
        card, proof = self.source()
        cutoff = clock(card['official_cutoff_at'])
        inputs = (
            (card, proof, dict(now=cutoff - timedelta(minutes=16))),
            (card, dict(proof, readback_at=(cutoff - timedelta(minutes=14)).isoformat()), {}),
            (dict(card, line_status='PROFILE_CARD_DISAGREEMENT'), proof, {}),
            (dict(card, line_groups=[[1, 2]]), proof, {}),
            (card, proof, dict(past=[dict(day='2030-01-15', race_id=card['race_id'])])),
            (card, proof, dict(failure=ValueError('fixture transport'))),
        )
        for source, witness, options in inputs:
            with self.subTest(options=options):
                public, private, _, simulate = self.invoke(source, witness, **options)
                simulate.assert_not_called()
                self.assertEqual(public['state'], 'HELD_NO_VERIFIED_LINE_HOLD_REPLAY')
                self.assertEqual(public['replayed_races'], 0)
                self.assertEqual(private['cases'], [])

    def test_only_result_revisions_strictly_before_input_contribute_to_training(self):
        card, proof = self.source()
        at = clock(card['official_cutoff_at']) - timedelta(minutes=15)
        target = replay.line_hold_inputs._target(card, proof, prediction_at=at.isoformat())
        history_day = '2030-01-14'
        earlier = (at - timedelta(days=1)).isoformat()

        def prior(race, result_at):
            row = dict(target, race_id=history_day.replace('-', '') + '98' + race, day=history_day,
                       cutoff_at=(at - timedelta(hours=22)).isoformat(),
                       available_at=earlier, source_verified_at=earlier,
                       official_result_authenticated=True, result_admission_status='ADMITTED',
                       result_source_observed_at=result_at, result_at=result_at, result_source_sha256='2' * 64,
                       result_rows=[dict(car=rider['car'], rank=rank, status='FINISHED')
                                    for rank, rider in enumerate(target['riders'], 1)])
            return dict(row, input_sha256=input_digest(row))

        admitted = prior('01', (at - timedelta(seconds=1)).isoformat())
        not_strictly_before = prior('02', at.isoformat())
        public, private, _, simulate = self.invoke(card, proof, past=[admitted, not_strictly_before])
        self.assertEqual(public['prior_history_races'], 1)
        self.assertEqual(public['replayed_races_with_prior_history'], 1)
        self.assertEqual(private['cases'][0]['prior_history']['history_races'], 2)
        self.assertEqual(private['cases'][0]['prior_history']['strict_races'], 1)
        self.assertEqual([row['race_id'] for row in simulate.call_args.args[1]], [admitted['race_id']])

    def test_rejects_noncanonical_scope_before_archive_access(self):
        for overrides in (dict(source_run_id='041'), dict(source_run_id=3), dict(index_commit='main'),
                          dict(config=SimulationConfig(trials=1, max_trials=1))):
            params = dict(index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture', config=SimulationConfig())
            with (self.subTest(overrides=overrides), patch.object(replay.records, 'RecordStore') as store,
                  self.assertRaisesRegex(ValueError, 'GORICAL_LINE_HOLD_REPLAY_SCOPE')):
                replay.run_line_hold_replay('.', '2030-01-15', **(params | overrides))
            store.assert_not_called()

    def test_prospective_preparation_uses_actual_clock_and_excludes_past_and_regular_slots(self):
        card, proof = self.source()
        cutoff = clock(card['official_cutoff_at'])
        day = cutoff.astimezone(replay.RACE_TIMEZONE).date().isoformat()
        started = cutoff - timedelta(minutes=25)
        past = dict(card, race_id=card['race_id'][:-2] + '02',
                    official_cutoff_at=(started - timedelta(minutes=1)).isoformat())
        regular = dict(card, race_id=card['race_id'][:-2] + '03')
        store = Mock(head=PIN, day=day)
        store.index = {'originals': {regular['race_id']: {}}, 'results': {}}
        cards = {item['race_id']: (item, proof) for item in (card, past, regular)}
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=(), history_verifier=lambda packet: dict(
            verified=True, independent=True, verifier='fixture', payload_sha256=digest(packet), receipt_sha256='1' * 64))
        with (patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=(cards, 1)),
              patch.object(replay, 'OfficialHistory', return_value=reader),
              patch.object(replay, 'predict', wraps=predict) as simulate):
            report, private = replay.prepare_line_hold_forecasts(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                now=lambda: started)
            retained, _ = replay.prepare_line_hold_forecasts(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                retained_slots={replay.forecast_slot(day, card['race_id'])}, now=lambda: started)
        self.assertEqual(report['prepared_races'], 1)
        self.assertEqual(report['source_cards_verified'], 2)
        self.assertEqual(report['target_result_reads'], 0)
        self.assertEqual(retained['prepared_races'], 0)
        self.assertEqual(len(private['cases']), 1)
        self.assertEqual(clock(private['cases'][0]['inputs_as_of']), started)
        self.assertEqual(private['cases'][0]['forecast']['coverage']['line_source'], 'unknown_no_assumed_team')
        simulate.assert_called_once()
        reader._latest.assert_not_called()

    def test_prospective_contests_have_a_fixed_budget_and_keep_all_controls(self):
        card, proof = self.source(CONTESTED)
        cutoff = clock(card['official_cutoff_at'])
        day = cutoff.astimezone(replay.RACE_TIMEZONE).date().isoformat()
        started = cutoff - timedelta(minutes=25)
        card['contest_layout'] = [[1, (2, 7), 3], [4, 5], [6]]
        cards = {card['race_id'][:-2] + f'{race:02}': (dict(card, race_id=card['race_id'][:-2] + f'{race:02}'), proof)
                 for race in (1, 2, 3)}
        store = Mock(head=PIN, day=day, index={'originals': {}})
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=(), history_verifier=Mock())
        order = []

        def simulate_control(inputs, history, **options):
            order.append('control')
            return predict(inputs, history, **options)

        def simulate_contest(inputs, history, seed):
            order.append('candidate')
            return predict(inputs, history, seed=seed, config=SimulationConfig())

        with (patch('race_ai.gorical.line_contest_study.study_active', return_value=True),
              patch('race_ai.gorical.line_contest_study.run_bounded_contest', side_effect=simulate_contest),
              patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=(cards, 0)) as restore,
              patch.object(replay, 'OfficialHistory', return_value=reader),
              patch.object(replay, 'predict', side_effect=simulate_control)):
            report, payload = replay.prepare_line_hold_forecasts(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture', now=lambda: started)
        self.assertEqual(report['prepared_races'], 3)
        self.assertEqual(report['target_result_reads'], 0)
        self.assertTrue(restore.call_args.kwargs['include_contest_layout'])
        self.assertEqual(order, ['control', 'control', 'control', 'candidate', 'candidate'])
        self.assertEqual(sum('contest_forecast' in case for case in payload['cases']), 2)
        self.assertEqual(sum('contest_study_sha256' in case for case in payload['cases']), 2)
        self.assertTrue(all(case['forecast']['coverage']['line_source'] == 'unknown_no_assumed_team'
                            for case in payload['cases']))

    def test_optional_prospective_candidate_failure_preserves_the_control(self):
        card, proof = self.source(CONTESTED)
        cutoff = clock(card['official_cutoff_at'])
        day = cutoff.astimezone(replay.RACE_TIMEZONE).date().isoformat()
        started = cutoff - timedelta(minutes=25)
        card['contest_layout'] = [[1, (2, 7), 3], [4, 5], [6]]
        cards = {card['race_id'][:-2] + f'{race:02}': (dict(card, race_id=card['race_id'][:-2] + f'{race:02}'), proof)
                 for race in (1, 2, 3)}
        store = Mock(head=PIN, day=day, index={'originals': {}})
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=(), history_verifier=Mock())

        with (patch('race_ai.gorical.line_contest_study.study_active', return_value=True),
              patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards', return_value=(cards, 0)),
              patch.object(replay, 'OfficialHistory', return_value=reader),
              patch.object(replay, 'predict', wraps=predict) as controls,
              patch('race_ai.gorical.line_contest_study.run_bounded_contest',
                    side_effect=TimeoutExpired(['python'], 5)) as bounded):
            report, payload = replay.prepare_line_hold_forecasts(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture', now=lambda: started)
        self.assertEqual(controls.call_count, 3)
        self.assertEqual(bounded.call_count, 2)
        self.assertEqual(report['prepared_races'], 3)
        self.assertEqual(len(payload['cases']), 3)
        self.assertTrue(all('contest_forecast' not in case for case in payload['cases']))

    def test_prospective_preparation_holds_a_forecast_that_missed_the_live_clock(self):
        card, proof = self.source()
        cutoff = clock(card['official_cutoff_at'])
        day = cutoff.astimezone(replay.RACE_TIMEZONE).date().isoformat()
        started = cutoff - timedelta(minutes=25)
        store = Mock(head=PIN, day=day)
        store.index = {'originals': {}, 'results': {}}
        reader = Mock()
        reader._arguments_for_target.return_value = dict(history_records=(), history_verifier=lambda packet: dict(
            verified=True, independent=True, verifier='fixture', payload_sha256=digest(packet), receipt_sha256='1' * 64))
        with (patch.object(replay.records, 'RecordStore', return_value=store),
              patch.object(replay.line_hold_inputs, 'restore_cards',
                           return_value=({card['race_id']: (card, proof)}, 0)),
              patch.object(replay, 'OfficialHistory', return_value=reader)):
            times = iter((started, started, cutoff - timedelta(minutes=14)))
            report, private = replay.prepare_line_hold_forecasts(
                '.', day, index_commit=PIN, source_run_id=SOURCE_RUN, private_pem=b'fixture',
                now=lambda: next(times))
        self.assertEqual(report['prepared_races'], 0)
        self.assertEqual(private['cases'], [])
