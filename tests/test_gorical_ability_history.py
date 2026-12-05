"""Fixed official study of the GORICAL baseline's history horizon."""

from copy import deepcopy
import unittest

from race_ai.gorical import official
from research.chatgpt_dt_r1.policy import clock


AT = clock('2026-12-02T00:33:00Z')
ENTRANTS = [dict(number=car, rider_id=f'official:{car:06d}', pre_rating=None, age=None, style=None)
            for car in (1, 2, 3)]


def history(day):
    return dict(race_id=day.replace('-', '') + '2801', activity_day=day,
                available_at=day + 'T04:00:00Z', entrants=deepcopy(ENTRANTS), finish=[1, 2, 3])


class AbilityHistoryTests(unittest.TestCase):
    def test_exact_seven_days_and_added_days_eight_through_fourteen(self):
        s = [history('2026-11-25'), history('2026-12-01')]
        extra = [history('2026-11-18'), history('2026-11-24')]
        self.assertEqual(official._ability_history_support(s, extra + s, ENTRANTS, AT), (2, 6, 3))
        self.assertEqual(official._ability_history_support(s, s, ENTRANTS, AT), (0, 0, 0))

    def test_rejects_changed_dropped_conflicting_future_and_out_of_window_history(self):
        s = [history('2026-11-25'), history('2026-12-01')]
        for long in (
            s[:1], [dict(s[0], finish=[2, 1, 3]), s[1]], s[::-1], s+s,
            [history('2026-11-17')] + s, [history('2026-12-02')] + s,
            [dict(history('2026-11-24'), available_at=AT.isoformat())] + s,
        ):
            with self.subTest(long=long), self.assertRaises(ValueError):
                official._ability_history_support(s, long, ENTRANTS, AT)

    def test_same_default_model_and_seed_reaches_distinct_distributions(self):
        from race_ai.gorical import model

        card = dict(race_id='202612022801', cutoff_at='2026-12-02T00:48:00Z',
                    inputs_as_of=AT.isoformat(), entrants=ENTRANTS, lines=[[1, 2], [3]])
        short_history = [history('2026-12-01')]
        older = dict(history('2026-11-24'), finish=[3, 1, 2])
        inputs = official.OfficialInputs(card, short_history)
        config = model.SimulationConfig(trials=64, max_trials=64)
        short, long, support = official._ability_history_forecasts(
            inputs, [older] + short_history, model.predict, config)
        self.assertEqual(support, (1, 3, 3))
        self.assertEqual(short['seed'], long['seed'])
        self.assertEqual(short['config'], long['config'])
        self.assertNotEqual(short['training_sha256'], long['training_sha256'])
        self.assertNotEqual(short['trifecta'], long['trifecta'])
        a, b, support = official._ability_history_forecasts(inputs, short_history, model.predict, config)
        self.assertIs(a, b)
        self.assertEqual(support, (0, 0, 0))

    def test_fixed_four_day_pairing_and_coverage_hold(self):
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from race_ai import keirin_github_evidence_client, keirin_official_nationwide_records
        from research.chatgpt_dt_r1 import official_history, venues

        def store(_repo, date, **_):
            race_id = date.replace('-', '') + '2801'
            meta = dict(race_id=race_id, cutoff_at=date + 'T00:48:00Z', evidence_sha256='a' * 64)
            return SimpleNamespace(head=official.ABILITY_HISTORY_ARCHIVE, day=date,
                                   index=dict(originals={race_id: meta}, results={race_id: []}))

        def source(store, race_id, *, at, **_):
            date = store.day
            short_day = (clock(at).date() - timedelta(days=1)).isoformat()
            card = dict(race_id=race_id, cutoff_at=date + 'T00:48:00Z', inputs_as_of=at,
                        entrants=ENTRANTS, lines=[[1, 2], [3]])
            return official.OfficialInputs(card, [history(short_day)],
                dict(target=dict(day=date), history_args=dict(history_records=[dict(day=short_day)])),
                dict(history_snapshot_sha256='b' * 64))

        def expanded(_reader, target, at, lookback):
            self.assertEqual(lookback, 14)
            date = clock(at).date()
            dates = [(date - timedelta(days=lag)).isoformat() for lag in (8, 1)]
            projected = [history(prior) for prior in dates]
            projected[0]['finish'] = [3, 2, 1]
            return [dict(day=prior) for prior in dates], projected, None, dict(history_snapshot_sha256='c'*64)

        def result(store, meta, _versions, _at):
            date = store.day
            if date == official.ABILITY_HISTORY_DAYS[-1]:
                return None
            return dict(race_id=meta['race_id'], cutoff_at=meta['cutoff_at'], day=date, venue_code='28',
                        source_original_evidence_sha256=meta['evidence_sha256'],
                        result_revision_evidence_sha256='d'*64, official_back_leader_car=2,
                        result_at=date+'T04:00:00Z', source_admission_status='ADMITTED',
                        result_admission_status='ADMITTED', official_result_authenticated=True,
                        riders=[dict(car=car, official_registration_id=f'{car:06d}', competition_points=None)
                                for car in (1, 2, 3)],
                        result_rows=[dict(car=car, rank=car, status='FINISHED') for car in (1, 2, 3)])

        reader = Mock()
        reader._latest.side_effect = result
        with (patch.object(keirin_official_nationwide_records, 'RecordStore', side_effect=store),
              patch.object(keirin_official_nationwide_records, 'prefetch_original_sources'),
              patch.object(keirin_github_evidence_client, 'GitHubEvidenceClient'),
              patch.object(official_history, 'OfficialHistory', return_value=reader),
              patch.object(venues.VenueStore, 'load'),
              patch.object(official, '_source_bundle', side_effect=source),
              patch.object(official, '_verified_history_for_target', side_effect=expanded)):
            public, private = official.run_ability_history_replay(
                '.', official.ABILITY_HISTORY_DAYS[0], index_commit=official.ABILITY_HISTORY_ARCHIVE,
                private_pem=b'fixture')
        self.assertEqual(public['counts']['strict_matches'], 3)
        self.assertEqual(public['counts']['strict_result_held'], 1)
        self.assertEqual(public['counts']['matched_added_target_rider_starts'], 9)
        self.assertEqual(public['paired_jst_days'], 3)
        self.assertEqual(public['state'], 'HOLD_INSUFFICIENT_MATCHED_HISTORY')
        self.assertEqual(private['scores']['current_7d']['trifecta']['races'], 3)
        self.assertEqual(private['scores']['candidate_14d']['trifecta']['races'], 3)
        self.assertEqual(set(public['per_day']), set(official.ABILITY_HISTORY_DAYS))
        self.assertNotIn('hit1', repr(public))


    def test_screen_uses_hit1_and_cannot_adopt_without_future_validation(self):
        from race_ai.gorical.model import SimulationConfig

        public = dict(paired_jst_days=4, counts=dict(matched_added_target_rider_starts=1))
        current = dict(races=100, hit1=3, hit4=12, log_loss=5., brier=.9, ece_10_equal_width=.3)
        better = dict(current, hit1=4, log_loss=4.9, brier=.8)
        inputs = dict(scores=dict(current_7d={'trifecta': current}, candidate_14d={'trifecta': better}),
                      candidate_minus_current_log_loss_ci95=dict(trifecta=[-.2, -.01]))
        choose = lambda: official._ability_history_decision(public, inputs, SimulationConfig())
        decision = choose()
        key = 'official_ability_history_14d'
        self.assertEqual(decision['decisions'][key]['state'], 'FUTURE_VALIDATION_REQUIRED')
        self.assertFalse(decision['operational_model_changed'])
        better['hit1'] = 2
        self.assertEqual(choose()['decisions'][key]['reasons'], ['MAIN_TRIFECTA_HIT1_REGRESSION'])
        public['counts']['matched_added_target_rider_starts'] = 0
        self.assertEqual(choose()['decisions'][key]['state'], 'HOLD_INSUFFICIENT_MATCHED_HISTORY')

    def test_protected_cli_validates_run_before_using_key_and_prints_only_projection(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        import json
        import os
        from pathlib import Path
        from unittest.mock import patch

        from race_ai.gorical.score_privacy import ABILITY_HISTORY_METRICS_SCOPE
        from scripts import keirin_gorical

        flags = ['official-ability-history-replay', '--repo', '.', '--day', official.ABILITY_HISTORY_DAYS[0],
                 '--index-commit', official.ABILITY_HISTORY_ARCHIVE, '--sealed-metrics', 'cipher.json']
        public = dict(schema=official.ABILITY_HISTORY_PUBLIC_SCHEMA, counts=dict(strict_matches=101))
        details = dict(trifecta_hit1=7)
        env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI',
               'GITHUB_REPOSITORY_ID': '1416489937', 'GITHUB_REF_PROTECTED': 'true',
               'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_JOB': 'official-replay',
               'GITHUB_WORKFLOW_REF': 'haji84/RACE-AI/.github/workflows/keirin-gorical-research.yml@refs/heads/main',
               'GITHUB_REF': 'refs/heads/main', 'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ATTEMPT': '2',
               'RACE_AI_KEIRIN_PRIVATE_RSA_PEM': 'fixture-only'}
        with (patch.dict(os.environ, env, clear=True), patch.object(keirin_gorical, 'check_output', return_value='a'*40),
              patch.object(official, 'run_ability_history_replay', return_value=(public, details)) as runner,
              patch.object(keirin_gorical, '_seal_metrics_report', return_value=public) as seal,
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            self.assertEqual(keirin_gorical.main(flags), 2)
            runner.assert_not_called()
            self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')
            os.environ['GITHUB_RUN_ATTEMPT'] = '1'
            self.assertEqual(keirin_gorical.main(flags), 0)
        runner.assert_called_once_with(Path('.'), official.ABILITY_HISTORY_DAYS[0],
                                      index_commit=official.ABILITY_HISTORY_ARCHIVE, private_pem=b'fixture-only')
        self.assertEqual(seal.call_args.args[1:], (public, details, ABILITY_HISTORY_METRICS_SCOPE))
        self.assertEqual(json.loads(output.getvalue()), public)
        self.assertNotIn('trifecta_hit1', output.getvalue())
