"""Synthetic checks only, never actual-race evidence."""
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from functools import partial
from hashlib import sha256
from itertools import permutations
from io import StringIO
import json
from math import nextafter, inf
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from scripts import keirin_dt_r1_future_settle as settle
from scripts import keirin_dt_r1_future_shadow as shadow

DAY = '2026-11-28'
RACES = ['202611282401', '202611282402', '202611282403']


def forecast(rid):
    triples = [dict(cars=list(t), probability=1/6) for t in permutations((1,2,3), 3)]
    exactas = [dict(cars=list(t), probability=1/6) for t in permutations((1,2,3), 2)]
    return dict(race_id=rid, day=DAY, status='READY', model_sha256=shadow.MODEL_SHA,
                input_sha256='a'*64, riders=[{'car': car} for car in (1, 2, 3)],
                trifectas=triples, exactas=exactas)


class FutureSettlementTests(unittest.TestCase):
    def test_fixed_order_profile_scores_only_after_all_twenty_three_paired_originals(self):
        day = '2026-11-30'
        races = [f'2026113099{i:02d}' for i in range(1, 36)]
        selected = races[7:30]
        meta = {rid: dict(evidence_sha256='same', cutoff_at=day+'T16:00:00+09:00') for rid in races}
        replayed = {rid: (forecast(rid), forecast(rid), meta[rid]) for rid in selected}
        prefixes = {rid: dict(joint_best=[1, 2, 3], exacta_first=[1, 3, 2]) for rid in selected}
        store = SimpleNamespace(day=day, index=dict(originals=deepcopy(meta)), read_cipher=Mock())
        report = dict(registered_races=35, independently_timed_candidates=23)

        def outcome(_, rid, *args):
            if rid == selected[0]:
                return dict(race_id=rid, day=day, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])
            return dict(race_id=rid, day=day, result_status='MISSING_SAVED_RESULT')

        with (patch.object(settle, '_prefetch_result_ciphers') as prefetch,
              patch.object(settle, '_result_row', side_effect=outcome) as result):
            held = settle._score_fixed_order_profile(report, dict(list(replayed.items())[:-1]), prefixes, store, b'', lambda: None)
            self.assertEqual(held['pair_hold'], 'ORDER_PROFILE_REPLAY_INCOMPLETE')
            self.assertEqual((held['target_result_checks'], held['scoring_runs']), (0, 0))
            store.index['originals'][selected[0]] = {'changed': True}
            changed = settle._score_fixed_order_profile(report, replayed, prefixes, store, b'', lambda: None)
            self.assertEqual(changed['pair_hold'], 'ORDER_PROFILE_RESULT_ORIGINAL_CHANGED')
            prefetch.assert_not_called()
            result.assert_not_called()
            store.index['originals'][selected[0]] = meta[selected[0]]
            scored = settle._score_fixed_order_profile(report, replayed, prefixes, store, b'', lambda: None)
        self.assertEqual(list(prefetch.call_args.args[1]), selected)
        self.assertEqual([call.args[1] for call in result.call_args_list], selected)
        self.assertEqual(store.read_cipher.call_count, 23)
        self.assertEqual((scored['registered_races'], scored['both_replayed'], scored['common_official_scorable'],
                          scored['outside_comparison'], scored['target_result_checks'], scored['scoring_runs']), (35, 23, 1, 12, 23, 1))
        self.assertEqual((scored['trifecta_prefix_trial']['joint_top_hits'],
                          scored['trifecta_prefix_trial']['exacta_prefix_rule_hits']), (1, 0))
        self.assertNotIn(selected[0], json.dumps(scored))

    def test_order_profile_diagnosis_requires_the_fixed_day_and_producer(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--diagnose-order-profile']
        for day, producer in ((DAY, '46303930955'), ('2026-11-30', '46288235694')):
            with patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*args, '--day', day, '--order-only-producer', producer])
                run.assert_not_called()

    def test_fixed_order_profile_settlement_pins_results_separately_from_originals(self):
        day = '2026-11-30'
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            latest = 'b'*40
            recovery, pre_result, official = object(), object(), object()
            aggregate = dict(both_replayed=23, common_official_scorable=4, scoring_runs=1)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'a'*40)),
                  patch.object(settle, '_preflight_fixed_profile_runtime', return_value=(recovery, None)) as gate,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value=latest),
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore', side_effect=[pre_result, official]) as store,
                  patch.object(settle, '_diagnose_order_profile', return_value=aggregate) as replay):
                result = settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                    day=day, archived_day=True, order_only_producer='46303930955', settle_order_profile=True)
            gate.assert_called_once_with(repo, day, 'a'*40, order_profile=True)
            self.assertEqual(lineage.call_args.args[1], settle.ORDER_PROFILE_ARCHIVE)
            self.assertEqual([call.kwargs['index_commit'] for call in store.call_args_list],
                             [settle.ORDER_PROFILE_ARCHIVE, latest])
            self.assertIs(replay.call_args.args[1], pre_result)
            self.assertIs(replay.call_args.kwargs['result_store'], official)
            self.assertIs(replay.call_args.kwargs['recovery'], recovery)
            self.assertEqual(result['state'], 'DT_ORDER_PROFILE_RESULTS_SCORED')
            self.assertEqual((result['forecast_archive_commit'], result['result_archive_commit']),
                             (settle.ORDER_PROFILE_ARCHIVE, latest))
            self.assertEqual(result['scoring_runs'], 1)

    def test_order_profile_diagnosis_holds_nonmatching_host_before_archive_fetch(self):
        with (patch.dict(os.environ, {'GITHUB_RUN_ID': '101'}), patch.object(settle.sys, 'version_info', (3, 12, 16)),
              patch.object(settle.continuation, '_runtime', return_value=(None, None, '2026-11-30', b'', 'a'*40)),
              patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime',
                    return_value=dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4)),
              patch.object(shadow, 'load_frozen') as models,
              patch.object(settle.records, 'fetch_partial_head') as archive,
              patch.object(settle, '_result_row') as results):
            report = settle.run_settlement(repo=None, private_root=None, owner_public_pem=None, owner_private_pem=b'',
                day='2026-11-30', archived_day=True, order_only_producer='46303930955', diagnose_order_profile=True)
        self.assertEqual(report['state'], 'HOLD_ORDER_PROFILE_RUNTIME_UNVERIFIED')
        self.assertEqual(report['reason'], 'ORDER_PROFILE_NATIVE_RUNTIME_CHANGED')
        self.assertEqual((report['planned_registered_races'], report['planned_candidates'], report['sampled_candidates']),
                         (35, 23, 0))
        self.assertIsNone(report['registered_races'])
        self.assertEqual((report['target_result_reads'], report['scoring_runs']), (0, 0))
        for unused in (models, archive, results):
            unused.assert_not_called()

    def test_order_profile_diagnosis_samples_fixed_cohort_and_stops_on_feature_mismatch(self):
        from research.chatgpt_dt_r1 import order_only_future_candidate
        from scripts import keirin_dt_r1_order_only_replay

        day = '2026-11-30'
        races = [f'2026113099{i:02d}' for i in range(1, 36)]
        current = SimpleNamespace(day=day, head=settle.ORDER_PROFILE_ARCHIVE, index={'results': {}})
        source = SimpleNamespace(day=day, head='e'*40, index={'results': {}})
        frozen, trial = {}, {}
        for i, rid in enumerate(races[:30]):
            slot = shadow.slot(day, rid)
            baseline_run = '46277892836' if i < 7 else '46292049258'
            candidate_run = '46288235694' if i < 7 else '46303930955'
            base = dict(summary=dict(reader_run_id=baseline_run, source_archive_commit=source.head))
            candidate = dict(summary=dict(reader_run_id=candidate_run, source_archive_commit=source.head,
                dt_producer_run_id=baseline_run, dt_manifest_sha256=sha256(settle.codec._canonical(base)).hexdigest()))
            entry = dict(bindings={'input_sha256': 'a'*64}, clocks={'cutoff_at': day+'T16:00:00+09:00'})
            frozen[slot] = dict(cipher_path='frozen', manifest=base, entry=entry)
            trial[slot] = dict(cipher_path='candidate', manifest=candidate, entry=entry)
        recovery = SimpleNamespace(report=lambda: dict(matched=2, attempted=2, cases=2))
        events = []

        def restore(_, raw, manifest, store, rid, *args, **kwargs):
            events.append(('frozen', rid))
            self.assertIs(kwargs['exact_replay'], recovery)
            if rid == races[7]:
                raise settle.SettlementError('FEATURE_OR_SOURCE_REPLAY_CHANGED', 'FEATURE_ROW_CHANGED')
            kwargs['primary_numerical_counts'].update(alternate_exact=1, cold_market_hash_held=1)
            kwargs['authenticated_primary_rows'][rid] = dict(verified=rid)

        def native(_, raw, manifest, store, rid, *args, **kwargs):
            self.assertEqual(kwargs['baseline_row'], {'verified': rid})
            events.append(('candidate', rid))
            if rid == races[8]:
                raise keirin_dt_r1_order_only_replay.OrderOnlyReplayError('ORDER_ONLY_REPLAY_FEATURE_ROW_CHANGED')

        with (patch.object(settle, '_load_registry', return_value={'registered_race_ids': races}),
              patch.object(settle.batch_retention, 'read_retained_forecasts', side_effect=[trial, frozen]),
              patch.object(settle.records, 'RecordStore', return_value=source),
              patch.object(order_only_future_candidate, 'load_frozen'), patch.object(settle.codec, 'verified_evidence_reader'),
              patch.object(settle, 'OfficialHistory'), patch.object(settle.archive, 'read_blob_bytes', return_value=b'fixture'),
              patch.object(settle, '_forecast_from_original', side_effect=restore),
              patch.object(keirin_dt_r1_order_only_replay, 'replay_order_only', side_effect=native),
                      patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime',
                            return_value=dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)),
              patch.object(settle, '_prefetch_result_ciphers') as prefetch, patch.object(settle, '_result_row') as result):
            report = settle._diagnose_order_profile(None, current, b'', None, None, None, repo=None, recovery=recovery)
        self.assertEqual(events, [('frozen', races[7]), ('frozen', races[8]), ('candidate', races[8]),
                                  ('frozen', races[9]), ('candidate', races[9])])
        self.assertEqual((report['registered_races'], report['independently_timed_candidates'],
                          report['sampled_candidates'], report['fixed_baseline_exact'], report['native_candidate_exact']),
                         (35, 23, 3, 2, 1))
        self.assertEqual(report['no_history_control']['market_hash_held'], 2)
        self.assertEqual(report['replay_holds'],
                         {'FEATURE_OR_SOURCE_REPLAY_CHANGED': 1, 'ORDER_ONLY_REPLAY_FEATURE_ROW_CHANGED': 1})
        prefetch.assert_not_called()
        result.assert_not_called()

    def test_order_only_reads_a_result_only_after_both_first_originals_replay(self):
        from research.chatgpt_dt_r1 import order_only_future_candidate, replay_numerics
        from scripts import keirin_dt_r1_order_only_replay

        current = SimpleNamespace(day=DAY, head='9' * 40)
        source = SimpleNamespace(index={'originals': {rid: {'cutoff_at': 'sealed'} for rid in RACES}})
        slots = [shadow.slot(DAY, rid) for rid in RACES]
        entry = dict(manifest=dict(summary=dict(reader_run_id='123', source_archive_commit='8' * 40)),
                     cipher_path='fixture.sealed.json', entry={})
        candidate_slots = {slot: entry for slot in slots}
        frozen_slots = dict(candidate_slots)
        order_of_replay = []
        candidate_probes = []
        timed_history = object()
        recovery = Mock()
        recovery.report.return_value = dict(max_cases=14, max_seconds=40)

        def frozen_replay(*args, **kwargs):
            rid = args[4]
            order_of_replay.append((rid, 'frozen'))
            kwargs['feature_rows'][rid] = ({}, {})
            return forecast(rid)

        def candidate_replay(*args, **kwargs):
            rid = args[4]
            order_of_replay.append((rid, 'candidate'))
            if kwargs.get('numerical_probe') is not None:
                candidate_probes.append(kwargs['numerical_probe'])
            if rid == RACES[2]:
                raise keirin_dt_r1_order_only_replay.OrderOnlyReplayError(
                    'ORDER_ONLY_REPLAY_FORECAST_CHANGED', diagnostic='SMALL_NUMERIC_DIFFERENCE')
            if rid == RACES[0]:
                kwargs['prefix_trials'][rid] = dict(policy='dt-r1-best-exacta-then-third-v1',
                    joint_best=[1, 2, 3], exacta_first=[1, 3, 2])
            if 'half_lap_trials' in kwargs:
                self.assertIs(kwargs['half_lap_history'], timed_history)
                order_of_replay.append((rid, 'after-the-fact study'))
                kwargs['half_lap_trials'][rid] = (dict(
                    forecast=forecast(rid), features_changed=False, prior_timed_race_exposures=0,
                    prior_timed_rider_finish_exposures=0) if rid == RACES[0] else
                    dict(hold='ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED'))
            return forecast(rid)

        def result(*args):
            order_of_replay.append((args[1], 'result'))
            return dict(race_id=args[1], day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])

        def score(opt_in, *, frozen_mismatch=None, diagnose_order_numerics=False,
                  prospective_order_half_lap=False, half_lap_init_fails=False,
                  cold_control_changed=False, recovered=False):
            order_of_replay.clear()

            def with_half_lap(store):
                self.assertIs(store, source)
                order_of_replay.append(('history', 'optional view'))
                if half_lap_init_fails:
                    raise ValueError('fixture optional view failed')
                return timed_history

            history = Mock()
            history.with_half_lap.side_effect = with_half_lap

            def frozen_with_diagnostic(*args, **kwargs):
                rid = args[4]
                if cold_control_changed and rid == RACES[0] and not (
                        recovered and kwargs.get('exact_replay') is recovery):
                    order_of_replay.append((rid, 'frozen'))
                    raise settle.SettlementError('FEATURE_OR_SOURCE_REPLAY_CHANGED',
                                                'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED')
                if frozen_mismatch and args[4] == RACES[2]:
                    order_of_replay.append((args[4], 'frozen'))
                    raise settle.SettlementError(*frozen_mismatch)
                return frozen_replay(*args, **kwargs)

            with (patch.object(settle, '_load_registry', return_value={'registered_race_ids': RACES}),
                  patch.object(settle.batch_retention, 'read_retained_forecasts',
                               side_effect=(candidate_slots, frozen_slots)),
                  patch.object(settle.records, 'RecordStore', return_value=source),
                  patch.object(settle, 'OfficialHistory', return_value=history) as create_history,
                  patch.object(settle, '_prefetch_result_ciphers'),
                  patch.object(order_only_future_candidate, 'load_frozen'),
                  patch.object(settle.archive, 'read_blob_bytes', return_value=b'cipher'),
                  patch.object(settle, '_forecast_from_original', side_effect=frozen_with_diagnostic),
                  patch.object(keirin_dt_r1_order_only_replay, 'replay_order_only', side_effect=candidate_replay),
                  patch.object(replay_numerics, 'ExactReplayRecovery', return_value=recovery) as create_recovery,
                  patch.object(settle, '_result_row', side_effect=result)):
                report = settle._score_order_only_day(None, current, b'private', None, None, None,
                    lambda: None, repo=None, producer_run='123', compare_order_half_lap=opt_in,
                    diagnose_order_numerics=diagnose_order_numerics,
                    prospective_order_half_lap=prospective_order_half_lap)
            create_history.assert_called_once_with(source, b'private')
            if opt_in or prospective_order_half_lap:
                history.with_half_lap.assert_called_once_with(source)
            else:
                history.with_half_lap.assert_not_called()
            if not prospective_order_half_lap:
                create_recovery.assert_not_called()
            return report

        expected = [(RACES[0], 'frozen'), (RACES[0], 'candidate'),
                    (RACES[1], 'frozen'), (RACES[1], 'candidate'), (RACES[2], 'frozen'), (RACES[2], 'candidate'),
                    (RACES[0], 'result'), (RACES[1], 'result')]
        report = score(False)
        self.assertEqual(order_of_replay, expected)
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['retained_trial_first_originals'], 3)
        self.assertEqual(report['common_official_scorable'], 2)
        self.assertNotIn('proper_scores', json.dumps(report))
        self.assertEqual(report['replay_holds'], {'ORDER_ONLY_REPLAY_FORECAST_CHANGED': 1})
        self.assertEqual(report['forecast_replay_diagnostics'], {'SMALL_NUMERIC_DIFFERENCE': 1})
        self.assertEqual(report['trifecta_prefix_trial'], dict(
            policy='dt-r1-best-exacta-then-third-v1', replayed_policy_originals=1,
            common_official_scorable=1, joint_top_hits=1, exacta_prefix_rule_hits=0))
        self.assertNotIn('exacta_first', json.dumps(report))
        timed = score(True)
        self.assertEqual(order_of_replay, [('history', 'optional view'), *expected[:2],
            (RACES[0], 'after-the-fact study'),
            *expected[2:4], (RACES[1], 'after-the-fact study'), *expected[4:]])
        timing_report = timed.pop('order_half_lap_study')
        self.assertEqual(timed, report)
        self.assertEqual((timing_report['backed_originals'], timing_report['replayed_pairs'],
                          timing_report['common_official_scorable']), (2, 1, 1))
        self.assertEqual(timing_report['holds'], {'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED': 1})

        init_failed = score(True, half_lap_init_fails=True)
        self.assertEqual(order_of_replay, [('history', 'optional view'), *expected])
        failed_timing_report = init_failed.pop('order_half_lap_study')
        self.assertEqual(init_failed, report)
        self.assertEqual(failed_timing_report['replayed_pairs'], 0)
        self.assertEqual(failed_timing_report['holds'], {'ORDER_ONLY_REPLAY_HALF_LAP_UNVERIFIED': 2})

        frozen_mismatches = (
            ('FROZEN_FORECAST_REPLAY_CHANGED', 'MARKET_ORDER_CHANGED'),
            ('FEATURE_OR_SOURCE_REPLAY_CHANGED', 'NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'),
        )
        for reason, diagnostic in frozen_mismatches:
            with self.subTest(reason=reason):
                frozen_hold = score(False, frozen_mismatch=(reason, diagnostic))
                self.assertEqual(order_of_replay, [*expected[:5], *expected[6:]])
                self.assertEqual(frozen_hold['replay_holds'], {reason: 1})
                self.assertEqual(frozen_hold['forecast_replay_diagnostics'], {diagnostic: 1})
                self.assertEqual(frozen_hold['common_official_scorable'], 2)

        diagnosis = score(False, diagnose_order_numerics=True)
        self.assertEqual(order_of_replay, expected[:-2])
        self.assertEqual(diagnosis['target_result_reads'], 0)
        self.assertEqual(diagnosis['both_replayed'], 2)
        self.assertEqual(diagnosis['replay_holds'], report['replay_holds'])
        self.assertEqual(len(candidate_probes), 3)
        self.assertTrue(all(probe is candidate_probes[0] for probe in candidate_probes))
        self.assertEqual(diagnosis['order_only_numerics'], candidate_probes[0].report())
        self.assertNotIn('metrics', diagnosis)
        self.assertNotIn('trifecta_prefix_trial', diagnosis)

        prospective = score(False, prospective_order_half_lap=True, cold_control_changed=True, recovered=True)
        self.assertEqual(order_of_replay, [('history', 'optional view'), *expected[:2],
            (RACES[0], 'after-the-fact study'),
            *expected[2:4], (RACES[1], 'after-the-fact study'), *expected[4:]])
        report = prospective['order_half_lap_study']
        self.assertEqual(report['scope'], 'PROSPECTIVELY_SEALED_ORDER_ONLY_OFFICIAL_HALF_LAP')
        self.assertTrue(report['prospectively_sealed'])
        self.assertEqual(report['common_official_scorable'], 1)
        self.assertEqual(report['replayed_pairs'], 1)
        self.assertEqual(prospective['exact_numerical_replay'], recovery.report.return_value)
        held = score(False, prospective_order_half_lap=True, cold_control_changed=True)
        self.assertNotIn((RACES[0], 'result'), order_of_replay)
        self.assertEqual(held['order_half_lap_study']['common_official_scorable'], 0)
        self.assertEqual(held['forecast_replay_diagnostics']['NO_HISTORY_CONTROL_MARKET_HASH_ONLY_CHANGED'], 1)
        old_only = settle._order_half_lap_report(
            {RACES[0]: forecast(RACES[0])}, {RACES[0]: {'hold': 'ORDER_ONLY_REPLAY_HALF_LAP_NOT_SEALED'}},
            [], prospectively_sealed=True)
        self.assertFalse(old_only['prospectively_sealed'])
        self.assertEqual(old_only['common_official_scorable'], 0)
        self.assertEqual(old_only['holds'], {'ORDER_ONLY_REPLAY_HALF_LAP_NOT_SEALED': 1})
        self.assertEqual(old_only['paired_one_point']['trifecta'],
                         dict(paired_races=0, difference=None, difference_ci95=None))

    def test_order_half_lap_flag_requires_day_and_existing_producer(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        for extra in ([], ['--day', DAY], ['--order-only-producer', '123']):
            with (self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                settle.main([*args, '--compare-order-half-lap', *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_OFFICIAL_RESULTS_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, '--compare-order-half-lap', '--day', DAY,
                                         '--order-only-producer', '123']), 0)
            self.assertIs(run.call_args.kwargs['compare_order_half_lap'], True)

    def test_order_numerics_cannot_request_settlement_or_other_comparisons(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--diagnose-order-numerics']
        scope = ['--day', DAY, '--order-only-producer', '123']
        for extra in ([], scope + ['--compare-order-half-lap'], scope + ['--compare-personal-history'],
                      scope + ['--compare-codex']):
            with (self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                settle.main([*args, *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_ORDER_NUMERICS_DIAGNOSED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, *scope]), 0)
            self.assertIs(run.call_args.kwargs['diagnose_order_numerics'], True)

    def test_order_numerics_reports_candidate_evidence_separately(self):
        cases = (
            (1, 0, 0, 'DT_ORDER_NUMERICS_DIAGNOSED', 'HOLD_NO_ELIGIBLE_FORECAST'),
            (0, 1, 1, 'DT_ORDER_NUMERICS_DIAGNOSED', 'EVALUATED'),
            (0, 0, 1, 'HOLD_NO_NUMERICAL_CONTROL_EVALUATED', 'HOLD_NO_PROFILE_EVALUATED'),
        )
        for frozen, candidate, eligible, state, candidate_state in cases:
            with self.subTest(frozen=frozen, candidate=candidate, eligible=eligible):
                report = dict(numerics=dict(profiles={'default': {'evaluated': frozen}}),
                    order_only_numerics=dict(eligible_forecasts=eligible,
                        profiles={'default': {'evaluated': candidate}}))
                self.assertEqual(settle._numerical_diagnosis_state(report), (state, candidate_state))

    def test_exact_numeric_recovery_requires_only_an_explicit_day(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--recover-exact-numerics']
        for extra in ([], ['--day', DAY, '--compare-codex'],
                      ['--day', DAY, '--compare-personal-history'],
                      ['--day', DAY, '--order-only-producer', '123']):
            with (self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                settle.main([*args, *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_OFFICIAL_RESULTS_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, '--day', DAY]), 0)
            self.assertTrue(run.call_args.kwargs['recover_exact_numerics'])

    def test_primary_pair_cli_is_separate_from_strict_settlement_and_other_studies(self):
        root = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        flag = ['--compare-codex-primary-only']
        for extra in ([], ['--day', DAY, '--compare-codex'], ['--day', DAY, '--compare-personal-history'],
                      ['--day', DAY, '--order-only-producer', '123'], ['--day', DAY, '--recover-exact-numerics'],
                      ['--day', DAY, '--probability-audit-output', '/sealed']):
            with self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*root, *flag, *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_CODEX_PRIMARY_PAIR_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*root, *flag, '--day', DAY]), 0)
            self.assertTrue(run.call_args.kwargs['compare_codex_primary_only'])
            self.assertFalse(run.call_args.kwargs['compare_codex'])
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_OFFICIAL_RESULTS_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*root, '--compare-codex', '--day', DAY]), 0)
            self.assertTrue(run.call_args.kwargs['compare_codex'])
            self.assertFalse(run.call_args.kwargs['compare_codex_primary_only'])

    def test_primary_numerics_cli_is_fixed_and_cannot_open_result_modes(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--diagnose-primary-numerics']
        for extra in ([], ['--day', DAY], ['--day', '2026-11-30', '--recover-exact-numerics'],
                      ['--day', '2026-11-30', '--compare-codex-primary-only'],
                      ['--day', '2026-11-30', '--probability-audit-archive', 'a'*40]):
            with self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*args, *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_PRIMARY_NUMERICS_DIAGNOSED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, '--day', '2026-11-30']), 0)
            self.assertTrue(run.call_args.kwargs['diagnose_primary_numerics'])

    def test_fixed_primary_profile_requires_the_outcome_free_diagnostic_and_pinned_python(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--day', '2026-11-30', '--confirm-primary-profile']
        with patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                settle.main(args)
            run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_PRIMARY_PROFILE_CONFIRMED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, '--diagnose-primary-numerics']), 0)
            self.assertTrue(run.call_args.kwargs['confirm_primary_profile'])
            self.assertTrue(run.call_args.kwargs['diagnose_primary_numerics'])
        with patch.object(settle.sys, 'version_info', (3, 12, 15)), patch.object(settle.continuation, '_runtime') as run:
            with self.assertRaisesRegex(settle.SettlementError, 'PRIMARY_PROFILE_PYTHON_RUNTIME_CHANGED'):
                settle.run_settlement(repo=None, private_root=None, owner_public_pem=None, owner_private_pem=None,
                    day='2026-11-30', archived_day=True, diagnose_primary_numerics=True, confirm_primary_profile=True)
            run.assert_not_called()

    def test_primary_numerics_replays_fixed_batches_in_reverse_without_opening_results(self):
        day = '2026-11-30'
        races = [f'2026113099{i:02d}' for i in range(1, 36)]
        retained = {}
        original_meta = {rid: {} for rid in races}
        current = SimpleNamespace(repo=object(), day=day, index={'originals': original_meta, 'results': {}},
                                  head='76b02fc7524a3ded5633080801cea653d205d5a3')
        for i, rid in enumerate(races[:30]):
            slot = shadow.slot(day, rid)
            run = '46277892836' if i < 7 else '46292049258'
            retained[slot] = dict(cipher_path='retained.sealed.json', entry=dict(slot_sha256=slot, state=shadow.READY),
                manifest=dict(summary=dict(reader_run_id=run, source_archive_commit='e'*40)))
        source = SimpleNamespace(day=day, index={'originals': original_meta, 'results': {}})
        seen = []
        recovery = SimpleNamespace(counts=Counter(), report=lambda: dict(matched=recovery.counts['matched'],
            cases=recovery.counts['attempted'], attempted=recovery.counts['attempted']))
        confirm_profile = False
        native_hold = races[0]
        tuple_unverified = False

        def verify(entry, raw, manifest, store, rid, *args, primary_numerical_counts, exact_replay, **kwargs):
            run = manifest['summary']['reader_run_id']
            self.assertIs(exact_replay, None if confirm_profile and run == '46277892836' else recovery)
            self.assertIs(store, source)
            seen.append(rid)
            primary_numerical_counts['cold_market_hash_held' if rid in races[:2] else 'cold_native_exact'] += 1
            if rid == native_hold:
                raise settle.SettlementError('FROZEN_FORECAST_REPLAY_CHANGED')
            if rid == races[29]:
                exact_replay.counts['attempted'] += 1
                if tuple_unverified:
                    raise settle.SettlementError('FROZEN_FORECAST_REPLAY_CHANGED', 'SMALL_NUMERIC_DIFFERENCE')
                exact_replay.counts['matched'] += 1
                primary_numerical_counts['alternate_exact'] += 1
            else:
                primary_numerical_counts['native_exact'] += 1
            return dict(forecast(rid), day=day)

        with (patch.object(settle, '_load_registry', return_value=dict(registered_race_ids=races)),
              patch.object(settle.batch_retention, 'read_retained_forecasts', return_value=retained),
              patch.object(settle.records, 'RecordStore', return_value=source),
              patch.object(settle.records, 'prefetch_original_sources', return_value='PINNED'),
              patch.object(settle.codec, 'verified_evidence_reader'),
              patch.object(settle.archive, 'read_blob_bytes', return_value=b'fixture'),
              patch.object(settle, '_forecast_from_original', side_effect=verify),
              patch.object(settle, '_score_registered') as score,
              patch.object(settle, '_prefetch_result_ciphers') as prefetch,
              patch.object(settle, '_result_row') as result):
            def diagnose():
                return settle._score_archived_day(None, current, b'', None, None, None, None, None,
                    exact_replay=recovery, diagnose_primary_numerics=True, confirm_primary_profile=confirm_profile)

            report = diagnose()
            self.assertEqual(seen, list(reversed(races[:30])))
            self.assertEqual(report['primary'], dict(native_exact=28, alternate_exact=1, unverified=1))
            self.assertEqual(report['no_history_control'], dict(native_exact=28, absent=0, market_hash_held=2,
                                                              unverified=0))
            self.assertEqual(report['alternate_cases_attempted_by_producer'], {'46277892836': 0, '46292049258': 1})
            self.assertEqual(report['target_result_reads'], 0)
            for rid in races:
                self.assertNotIn(rid, json.dumps(report))
            confirm_profile = True
            seen.clear()
            recovery.counts.clear()
            confirmed = diagnose()
            self.assertEqual(seen, list(reversed(races[:30])))
            self.assertEqual(confirmed['primary'], report['primary'])
            self.assertEqual(confirmed['fixed_profile_confirmation'], dict(producer_run_id='46292049258',
                profile_reference_run_id='46358221357', cohort_forecasts=23))
            retained.pop(shadow.slot(day, races[29]))
            with self.assertRaisesRegex(settle.SettlementError, 'PRIMARY_NUMERICS_COHORT_CHANGED'):
                diagnose()
            self.assertEqual(len(seen), 30)
            score.assert_not_called()
            prefetch.assert_not_called()
            result.assert_not_called()
            # Restore the pinned entry and exercise the separate paired mode.
            retained[shadow.slot(day, races[29])] = dict(cipher_path='retained.sealed.json',
                entry=dict(slot_sha256=shadow.slot(day, races[29]), state=shadow.READY),
                manifest=dict(summary=dict(reader_run_id='46292049258', source_archive_commit='e'*40)))
            result_store = SimpleNamespace(repo=current.repo, day=day, head='b'*40,
                index=dict(originals=deepcopy(original_meta), results={rid: object() for rid in races}),
                read_cipher=Mock())
            codex_store = SimpleNamespace(repo=current.repo, day=day, head=settle.CODEX_PROFILE_ARCHIVE,
                index=dict(originals=deepcopy(original_meta), results={}))

            def paired():
                recovery.counts.clear()
                return settle._score_archived_day(None, current, b'', None, None, None, lambda: None, None,
                    exact_replay=recovery, diagnose_primary_numerics=True, confirm_primary_profile=True,
                    codex_repo=object(), profile_result_store=result_store, profile_codex_store=codex_store)

            def read_result(store, rid, private, meta, now):
                self.assertIs(store, result_store)
                self.assertEqual(meta, original_meta[rid])
                if rid in races[2:]:
                    return dict(race_id=rid, day=day, result_status='MISSING_SAVED_RESULT')
                return dict(race_id=rid, day=day, result_status='VERIFIED_NORMAL', top3=[1, 2, 3])

            native_hold = None
            result.side_effect = read_result
            codex = {rid: dict(forecast(rid), day=day) for rid in races[:30]}
            score_pair = partial(settle._score_codex_pair, codex=codex, same_source=set(codex), retained=30, holds={})
            with patch.object(settle, '_prepare_codex_pair', return_value=score_pair) as peers:
                tuple_unverified = True
                held = paired()
                self.assertEqual(held['pair_hold'], 'PRIMARY_PROFILE_DT_REPLAY_INCOMPLETE')
                self.assertEqual((held['target_result_checks'], held['scoring_runs']), (0, 0))
                peers.assert_not_called()
                tuple_unverified = False
                result_store.index['originals'][races[1]] = {'changed': True}
                self.assertEqual(paired()['pair_hold'], 'PRIMARY_PROFILE_RESULT_ORIGINAL_CHANGED')
                peers.assert_not_called()
                result_store.index['originals'][races[1]] = original_meta[races[1]]
                result_store.read_cipher.side_effect = ValueError('UNVERIFIED_CIPHER')
                self.assertEqual(paired()['pair_hold'], 'PRIMARY_PROFILE_RESULT_ORIGINAL_CIPHER_UNVERIFIED')
                peers.assert_not_called()
                result_store.read_cipher.side_effect = None
                peers.side_effect = settle.SettlementError('CODEX_PROFILE_PEER_REPLAY_UNVERIFIED')
                self.assertEqual(paired()['pair_hold'], 'CODEX_PROFILE_PEER_REPLAY_UNVERIFIED')
                prefetch.assert_not_called()
                result.assert_not_called()
                peers.side_effect = None
                result_store.read_cipher.reset_mock()
                paired_report = paired()
            match = paired_report['metrics']['paired_codex']
            self.assertEqual((match['registered_day'], match['same_source_originals'], match['official_scorable_pairs']),
                             (35, 30, 2))
            self.assertEqual(paired_report['target_result_checks'], 30)
            self.assertEqual(paired_report['target_result_checks_basis'], 'PINNED_SLOTS_CHECKED')
            self.assertEqual(paired_report['scoring_runs'], 1)
            self.assertNotIn('target_result_reads', paired_report)
            self.assertEqual(paired_report['result_states']['OUTSIDE_PINNED_PAIR_COHORT'], 5)
            self.assertEqual([c.args[1] for c in result.call_args_list], races[:30])
            self.assertEqual(result_store.read_cipher.call_count, 30)
            self.assertEqual(set(prefetch.call_args.args[1]), set(races[:30]))
            self.assertTrue(peers.call_args.kwargs['require_fixed_cohort'])
            self.assertNotIn('proper_scores', json.dumps(paired_report))
            extra_slot = shadow.slot(day, races[30])
            extra = deepcopy(retained[shadow.slot(day, races[29])])
            extra['entry']['slot_sha256'] = extra_slot
            retained[extra_slot] = extra
            prefetch.reset_mock()
            result.reset_mock()
            with self.assertRaisesRegex(settle.SettlementError, 'PRIMARY_NUMERICS_COHORT_CHANGED'):
                paired()
            prefetch.assert_not_called()
            result.assert_not_called()

    def test_fixed_profile_settlement_holds_incompatible_runtime_before_archive_io(self):
        required = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
        for observed, profiles, reason in (
                (dict(exp_kernel='AVX2', blas_kernel='Haswell', blas_threads=4), {}, 'CODEX_PROFILE_NATIVE_RUNTIME_CHANGED'),
                (dict(exp_kernel=None, blas_kernel=None, blas_threads=None), {}, 'CODEX_PROFILE_NATIVE_RUNTIME_UNVERIFIED'),
                (required, {}, 'CODEX_PROFILE_FIXED_ALTERNATE_UNAVAILABLE')):
            with self.subTest(reason=reason):
                steps = []
                root = Path('/synthetic')
                day = '2026-11-30'
                runtime_receipt = (root, root, day, b'', 'a'*40)
                with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                      patch.object(settle.sys, 'version_info', (3, 12, 16)),
                      patch.object(settle.continuation, '_runtime', side_effect=lambda **kw:
                                   (steps.append('trusted_runtime'), runtime_receipt)[1]),
                      patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime',
                            side_effect=lambda: (steps.append('numerical_runtime'), observed)[1]),
                      patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery,
                      patch.object(shadow, 'load_frozen') as model,
                      patch.object(settle, 'GitHubEvidenceClient') as client,
                      patch.object(settle.archive, '_cmd') as git,
                      patch.object(settle.records, 'fetch_partial_head') as fetch,
                      patch.object(settle.records, 'RecordStore') as store,
                      patch.object(settle, '_result_row') as result):
                    recovery.return_value.report.return_value = dict(profiles=profiles)
                    out = settle.run_settlement(repo=root, private_root=root, owner_public_pem=None,
                        owner_private_pem=b'', day=day, archived_day=True, diagnose_primary_numerics=True,
                        confirm_primary_profile=True, settle_codex_primary_profile=True)
                self.assertEqual(steps, ['trusted_runtime', 'numerical_runtime'])
                self.assertEqual(out['state'], 'HOLD_CODEX_PROFILE_RUNTIME_UNVERIFIED')
                self.assertEqual(out['reason'], reason)
                self.assertEqual(out['native_runtime'], observed)
                self.assertEqual(out['required_native_runtime'], required)
                for key in ('registered_races', 'independently_timed_candidates', 'same_source_originals',
                            'official_scorable_pairs'):
                    self.assertIsNone(out[key])
                for key in ('target_result_reads', 'target_result_checks', 'scoring_runs', 'state_writes',
                            'provider_source_requests', 'new_forecasts', 'training_runs', 'formal_three_way_races'):
                    self.assertEqual(out[key], 0)
                self.assertEqual(recovery.call_count, int(observed == required))
                for unused in (model, client, git, fetch, store, result):
                    unused.assert_not_called()

    def test_fixed_profile_settlement_refuses_noncanonical_codex_ancestry_before_result_reads(self):
        day = '2026-11-30'
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            invalid_parent = settle.archive.GitCipherArchiveError('INDEX_COMMIT_OUTSIDE_OFFICIAL_ARCHIVE')
            with (patch.object(settle.sys, 'version_info', (3, 12, 16)),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'a'*40)),
                  patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime',
                        return_value=dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)),
                  patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b'*40),
                  patch.object(settle.records, '_check_archive_commit', side_effect=(None, invalid_parent)) as lineage,
                  patch.object(settle.records, 'RecordStore') as store,
                  patch.object(settle, '_prefetch_result_ciphers') as prefetch,
                  patch.object(settle, '_result_row') as result):
                recovery.return_value.report.return_value = dict(profiles={'openblas_haswell_avx2': {}})
                with self.assertRaisesRegex(settle.SettlementError, 'ARCHIVE_FETCH_UNVERIFIED'):
                    settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                        day=day, archived_day=True, diagnose_primary_numerics=True, confirm_primary_profile=True,
                        settle_codex_primary_profile=True)
                self.assertEqual([call.args[1] for call in lineage.call_args_list],
                    [settle.PRIMARY_NUMERICS_ARCHIVE, settle.CODEX_PROFILE_ARCHIVE])
                store.assert_not_called()
                prefetch.assert_not_called()
                result.assert_not_called()

    def test_compatible_fixed_profile_settlement_reuses_the_recovery_and_preserves_an_archive_hold(self):
        day = '2026-11-30'
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            held = dict(registered_races=35, independently_timed_candidates=30,
                        pair_hold='PRIMARY_PROFILE_DT_REPLAY_INCOMPLETE', target_result_checks=0, scoring_runs=0)
            runtime = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.sys, 'version_info', (3, 12, 16)),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'a'*40)),
                  patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime', return_value=runtime),
                  patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b'*40),
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore') as store,
                  patch.object(settle, '_score_archived_day', return_value=held) as score,
                  patch.object(settle, '_result_row') as result):
                recovery.return_value.report.return_value = dict(profiles={'openblas_haswell_avx2': {}})
                archived = [object(), object(), object()]
                store.side_effect = archived
                out = settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None,
                    owner_private_pem=b'', day=day, archived_day=True, diagnose_primary_numerics=True,
                    confirm_primary_profile=True, settle_codex_primary_profile=True)
                self.assertEqual([c.args[1] for c in lineage.call_args_list],
                                 [settle.PRIMARY_NUMERICS_ARCHIVE, settle.CODEX_PROFILE_ARCHIVE])
                self.assertEqual([c.kwargs['index_commit'] for c in store.call_args_list],
                                 [settle.PRIMARY_NUMERICS_ARCHIVE, 'b'*40, settle.CODEX_PROFILE_ARCHIVE])
                recovery.assert_called_once_with(repo, report_profiles=True, confirm_haswell_avx2=True)
                self.assertIs(score.call_args.kwargs['exact_replay'], recovery.return_value)
                self.assertIs(score.call_args.kwargs['profile_result_store'], archived[1])
                self.assertIs(score.call_args.kwargs['profile_codex_store'], archived[2])
                result.assert_not_called()
                self.assertEqual(out['state'], 'HOLD_NO_VERIFIED_CODEX_PROFILE_PAIR')
                for key, value in held.items():
                    self.assertEqual(out[key], value)

    def test_nov30_primary_probability_audit_reuses_confirmed_profile(self):
        pinned = 'a' * 40
        archived_result = dict(fixed_one_probability_audit={'state': 'SEALED'}, registered_races=35,
            independently_timed_candidates=30, forecast_holds={}, forecast_replay_diagnostics={},
            exact_numerical_replay={}, result_states={'VERIFIED_NORMAL': 29})
        for day, primary_only, profile_options in (
                ('2026-11-30', True, {'confirm_haswell_avx2': True}),
                ('2026-11-30', False, {}),
                ('2026-11-29', True, {})):
            with self.subTest(day=day, primary_only=primary_only), TemporaryDirectory() as folder:
                repo = Path(folder)
                with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                      patch.object(settle.sys, 'version_info', (3, 12, 16)),
                      patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c'*40)),
                      patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery,
                      patch('research.chatgpt_dt_r1.replay_numerics.numerical_runtime', return_value={}),
                      patch.object(shadow, 'load_frozen', return_value=(None, None)),
                      patch.object(settle.archive, '_cmd'),
                      patch.object(settle.records, 'fetch_partial_head', return_value='b'*40),
                      patch.object(settle.records, '_check_archive_commit') as lineage,
                      patch.object(settle.records, 'RecordStore'),
                      patch.object(settle, 'OfficialFeatureAudit'),
                      patch.object(settle, '_score_archived_day', return_value=archived_result) as score):
                    out = settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None,
                        owner_private_pem=b'', day=day, archived_day=True, recover_exact_numerics=True,
                        probability_audit_archive=pinned, probability_audit_output=repo / 'audit.sealed.json',
                        probability_audit_primary_only=primary_only)
                recovery.assert_called_once_with(repo, **profile_options)
                self.assertIs(score.call_args.kwargs['exact_replay'], recovery.return_value)
                context = score.call_args.kwargs['probability_audit'].keywords['context']
                self.assertEqual(context.get('replay_profile_reference_run_id'),
                                 settle.PRIMARY_PROFILE_REFERENCE_RUN if profile_options else None)
                lineage.assert_called_once()
                self.assertEqual(out['result_archive_commit'], pinned)
                self.assertEqual(out['state'], 'DT_FIXED_ONE_PROBABILITY_AUDIT_SEALED')

    def test_fixed_profile_pair_cli_only_allows_the_pinned_day_and_replay(self):
        args = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--settle-codex-primary-profile']
        fixed = ['--diagnose-primary-numerics', '--confirm-primary-profile']
        for extra in (['--day', '2026-11-30'], [*fixed, '--day', DAY],
                      [*fixed, '--day', '2026-11-30', '--compare-codex-primary-only']):
            with self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*args, *extra])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_CODEX_PROFILE_PAIR_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*args, *fixed, '--day', '2026-11-30']), 0)
            self.assertTrue(run.call_args.kwargs['settle_codex_primary_profile'])

    def test_codex_primary_avx2_cli_requires_an_exact_archive_and_only_the_explicit_day_pair(self):
        base = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        primary = ['--compare-codex-primary-only', '--day', '2026-12-01']
        pin = 'a' * 40
        for args in (
                ['--day', '2026-12-01', '--codex-primary-avx2-archive', pin],
                ['--compare-codex-primary-only', '--codex-primary-avx2-archive', pin],
                [*primary, '--codex-primary-avx2-archive', 'main'],
                [*primary, '--recover-exact-numerics', '--codex-primary-avx2-archive', pin],
                [*primary, '--compare-personal-history', '--codex-primary-avx2-archive', pin]):
            with self.subTest(args=args), patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*base, *args])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_CODEX_PRIMARY_PAIR_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*base, *primary, '--codex-primary-avx2-archive', pin]), 0)
        self.assertEqual(run.call_args.kwargs['codex_primary_avx2_archive'], pin)

    def test_codex_primary_avx2_pins_both_archives_and_reuses_only_the_measured_dt_recovery(self):
        day, pin = '2026-12-01', 'a' * 40
        native_runtime = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            current = object()
            attempts = {'matched': 22, 'max_cases': 23, 'max_seconds': 40}

            def score_day(*args, codex_repo, exact_replay, codex_primary_controls, **options):
                self.assertIs(args[1], current)
                self.assertEqual(codex_repo, repo)
                self.assertIs(exact_replay, recovery.return_value)
                self.assertIsNone(options['probability_audit'])
                self.assertIsNone(options['probability_cold_controls'])
                self.assertNotIn('profile_result_store', options)
                codex_primary_controls.update(control_absent=32, primary_replayed=3, encountered=3)
                return dict(registered_races=59, independently_timed_candidates=35, owner_originals_replayed=35,
                            exact_numerical_replay=attempts, pdca={},
                            metrics=dict(paired_codex=dict(same_source_originals=35, official_scorable_pairs=7)))

            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.sys, 'version_info', (3, 12, 16)),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c' * 40)),
                  patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime', return_value=native_runtime),
                  patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b' * 40) as fetch,
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore', return_value=current) as store,
                  patch.object(settle, '_lazy_back_trial'),
                  patch.object(settle, '_score_archived_day', side_effect=score_day) as score):
                recovery.return_value.report.return_value = {'profiles': {'openblas_haswell_avx2': {}}}
                args = dict(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                            day=day, archived_day=True, compare_codex_primary_only=True,
                            codex_primary_avx2_archive=pin)
                out = settle.run_settlement(**args)
                fetch.assert_called_once_with(store.call_args.args[0], with_ancestry=True)
                lineage.assert_called_once_with(store.call_args.args[0], pin)
                self.assertEqual(store.call_args.kwargs['index_commit'], pin)
                recovery.assert_called_once_with(repo, report_profiles=True, confirm_haswell_avx2=True)
                self.assertEqual(out['state'], 'DT_CODEX_PRIMARY_PAIR_SCORED')
                self.assertEqual(out['forecast_archive_commit'], pin)
                self.assertEqual(out['result_archive_commit'], pin)
                self.assertEqual(out['native_runtime'], native_runtime)
                self.assertEqual(out['python_version'], '3.12.16')
                self.assertEqual(out['exact_numerical_replay'], attempts)
                self.assertEqual(out['exact_primary_comparison']['no_history_control']['scored_pairs'], 0)
                self.assertEqual(out['provider_source_requests'], 0)
                self.assertEqual(out['state_writes'], 0)

                lineage.side_effect = settle.archive.GitCipherArchiveError('INDEX_COMMIT_OUTSIDE_OFFICIAL_ARCHIVE')
                store.reset_mock()
                score.reset_mock()
                with self.assertRaisesRegex(settle.SettlementError, 'ARCHIVE_FETCH_UNVERIFIED'):
                    settle.run_settlement(**args)
                store.assert_not_called()
                score.assert_not_called()

    def test_prior_pair_archive_requires_exclusive_primary_comparison(self):
        base = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--day', '2026-12-01']
        pin = ['--codex-prior-pair-archive', 'a' * 40]
        for options in (pin, ['--compare-codex-primary-only', *pin, '--codex-primary-avx2-archive', 'b' * 40]):
            with (self.subTest(options=options), redirect_stderr(StringIO()),
                  patch.object(settle, 'run_settlement') as run, self.assertRaises(SystemExit)):
                settle.main([*base, *options])
                run.assert_not_called()
        with (redirect_stdout(StringIO()), patch.object(settle, 'run_settlement', return_value={
                'state': 'DT_CODEX_PRIOR_PAIR_RESCORED'}) as run):
            self.assertEqual(settle.main([*base, '--compare-codex-primary-only', *pin]), 0)
            self.assertEqual(run.call_args.kwargs['codex_prior_pair_archive'], 'a' * 40)

    def test_prior_pair_sealed_forecast_stays_bound_to_riders_clocks_and_input(self):
        rid, day = RACES[0], DAY
        clocks = dict(prediction_at=day+'T10:30:00+09:00', cutoff_at=day+'T11:00:00+09:00')
        sealed = dict(forecast(rid), **clocks, model_id='chatgpt-dt-r1', cohort='prospective')
        row = dict(input_sha256='a'*64, feature_input_sha256='b'*64, source_attestation_sha256='c'*64)
        shared = {'input_sha256': row['input_sha256']}
        contents = dict(forecast=sealed, feature_row=row, shared_material=shared)
        entry = dict(clocks=clocks, bindings=dict(input_sha256=row['input_sha256'],
            feature_input_sha256=row['feature_input_sha256'], source_receipt_sha256=row['source_attestation_sha256'],
            shared_material_sha256=settle.digest(shared)))
        original = dict(day_jst=day, race_id=rid, snapshot=dict(riders=[{'car':car} for car in (1,2,3)]))
        manifest = dict(model=dict(model_id='chatgpt-dt-r1', model_sha256=shadow.MODEL_SHA))
        self.assertIs(settle._restore_prior_distribution(contents, entry, original, manifest), sealed)
        for changed, record in ((dict(sealed, input_sha256='d'*64), original),
                                (dict(sealed, prediction_at=day+'T10:31:00+09:00'), original),
                                (sealed, dict(original, snapshot=dict(riders=[{'car':car} for car in (1,2,4)])))):
            with self.subTest(changed=changed is sealed), self.assertRaisesRegex(settle.SettlementError,
                                                                                'PRIOR_PAIR_FORECAST_BINDING'):
                settle._restore_prior_distribution(dict(contents, forecast=changed), entry, record, manifest)

    def test_prior_pair_scoring_requires_both_canonical_pins_and_the_proven_originals(self):
        from scripts import keirin_dt_r1_prior_pair_evidence as proof

        day, pin, code = '2026-12-01', 'a' * 40, 'c' * 40
        old, current = object(), object()
        certificate = dict(prior_forecast_archive_commit=proof.PRIOR_ARCHIVE, independently_replayed_pairs=40)
        with TemporaryDirectory() as folder:
            repo = Path(folder)

            def score_day(work, target, private, trained, venues, client, now, legacy, **options):
                verify.assert_called_once_with(work, old, current)
                self.assertIs(target, current)
                self.assertIs(options['prior_pair_proof'], certificate)
                self.assertIs(options['codex_repo'], repo)
                self.assertIsNone(trained)
                self.assertIsNone(venues)
                return dict(owner_originals_replayed=40, pdca={},
                            metrics=dict(paired_codex=dict(official_scorable_pairs=17)))

            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', code)),
                  patch.object(settle, 'GitHubEvidenceClient') as client,
                  patch.object(shadow, 'load_frozen') as load_model,
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head'),
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore', side_effect=(current, old, current, old)) as store,
                  patch.object(proof, 'authenticate_prior_pair', return_value=certificate) as authenticate,
                  patch.object(proof, 'verify_unchanged_originals') as verify,
                  patch.object(settle, '_score_archived_day', side_effect=score_day) as score):
                options = dict(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                               day=day, archived_day=True, compare_codex_primary_only=True,
                               codex_prior_pair_archive=pin)
                result = settle.run_settlement(**options)
                work = store.call_args.args[0]
                self.assertEqual(lineage.call_args_list, [call(work, pin), call(work, proof.PRIOR_ARCHIVE)])
                self.assertEqual([item.kwargs['index_commit'] for item in store.call_args_list],
                                 [pin, proof.PRIOR_ARCHIVE])
                authenticate.assert_called_once_with(client.return_value, day)
                self.assertEqual(result['state'], 'DT_CODEX_PRIOR_PAIR_RESCORED')
                self.assertEqual(result['forecast_archive_commit'], proof.PRIOR_ARCHIVE)
                self.assertEqual(result['result_archive_commit'], pin)
                self.assertEqual(result['owner_originals_restored'], 40)
                self.assertEqual(result['primary_forecasts_recomputed'], 0)
                self.assertNotIn('pdca', result)

                verify.side_effect = ValueError('changed prediction tree')
                score.reset_mock()
                with self.assertRaisesRegex(settle.SettlementError, 'PRIOR_PAIR_ORIGINAL_TREES_UNVERIFIED'):
                    settle.run_settlement(**options)
                score.assert_not_called()
                load_model.assert_not_called()

    def test_prior_pair_blocks_all_result_reads_when_an_original_cannot_be_restored(self):
        day = '2026-12-01'
        races = [f'20261201{10+number//12:02d}{number%12+1:02d}' for number in range(59)]
        originals = {rid: {'evidence_sha256': rid} for rid in races}
        source = SimpleNamespace(index=dict(originals=originals))
        current = SimpleNamespace(day=day, head='b'*40, repo=Path('/reader'), index=source.index)
        manifest = dict(summary=dict(reader_run_id='123', source_archive_commit='a'*40))
        selected = {slot: dict(entry=dict(slot_sha256=slot), manifest=manifest)
                    for rid in races[:40] for slot in (shadow.slot(day, rid),)}
        with (patch.object(settle, '_load_registry', return_value={'registered_race_ids': races}),
              patch.object(settle.batch_retention, 'read_retained_forecasts', return_value=selected),
              patch.object(settle.records, 'RecordStore', return_value=source),
              patch.object(settle.records, 'prefetch_original_sources'),
              patch.object(settle, '_prepare_codex_pair', return_value=Mock()) as pair,
              patch.object(settle, '_replay_registered', return_value=(None, dict.fromkeys(races[:39]), {}, {})),
              patch.object(settle, '_score_replayed_registered') as score,
              patch.object(settle, '_prefetch_result_ciphers') as prefetch):
            with self.assertRaisesRegex(settle.SettlementError, 'PRIOR_PAIR_DT_ORIGINAL_AUTHENTICATION_FAILED'):
                settle._score_archived_day(None, current, b'', None, None, None, lambda: None, None,
                    codex_repo=current.repo, prior_pair_proof={'independently_replayed_pairs': 40})
            self.assertIs(pair.call_args.kwargs['prior_distribution'], settle._restore_prior_distribution)
            pair.side_effect = settle.SettlementError('CODEX_PROFILE_PEER_REPLAY_UNVERIFIED')
            with self.assertRaisesRegex(settle.SettlementError, 'CODEX_PROFILE_PEER_REPLAY_UNVERIFIED'):
                settle._score_archived_day(None, current, b'', None, None, None, lambda: None, None,
                    codex_repo=current.repo, prior_pair_proof={'independently_replayed_pairs': 40})
            score.assert_not_called()
            prefetch.assert_not_called()

    def test_codex_primary_avx2_runtime_hold_does_not_open_the_model_archive_or_results(self):
        day, pin = '2026-12-01', 'a' * 40
        repo = Path('/synthetic')
        supported = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
        for version, native, reason in (
                ((3, 12, 15), supported, 'CODEX_PROFILE_PYTHON_RUNTIME_CHANGED'),
                ((3, 12, 16), dict(supported, exp_kernel='AVX2'), 'CODEX_PROFILE_NATIVE_RUNTIME_CHANGED')):
            with (self.subTest(reason=reason), patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.sys, 'version_info', version),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c' * 40)),
                  patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime', return_value=native),
                  patch.object(shadow, 'load_frozen') as model,
                  patch.object(settle, 'GitHubEvidenceClient') as client,
                  patch.object(settle.records, 'fetch_partial_head') as fetch,
                  patch.object(settle, '_score_archived_day') as score):
                out = settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None,
                    owner_private_pem=b'', day=day, archived_day=True, compare_codex_primary_only=True,
                    codex_primary_avx2_archive=pin)
                self.assertEqual(out['state'], 'HOLD_CODEX_PROFILE_RUNTIME_UNVERIFIED')
                self.assertEqual(out['reason'], reason)
                self.assertEqual(out['requested_archive_commit'], pin)
                self.assertNotIn('forecast_archive_commit', out)
                self.assertEqual([out[key] for key in ('target_result_reads', 'scoring_runs',
                                                      'provider_source_requests', 'state_writes')], [0] * 4)
                for unused in (model, client, fetch, score):
                    unused.assert_not_called()

    def test_history_avx2_cli_requires_the_strict_explicit_day_settlement(self):
        base = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        day = ['--day', '2026-12-01']
        pin = ['--history-avx2-archive', 'a' * 40]
        for args in (day + pin, ['--recover-exact-numerics'] + pin,
                     day + pin + ['--compare-codex-primary-only'],
                     day + pin + ['--recover-exact-numerics', '--probability-audit-archive', 'b' * 40],
                     day + ['--recover-exact-numerics', '--history-avx2-archive', 'main']):
            with self.subTest(args=args), patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    settle.main([*base, *args])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={'state': 'DT_OFFICIAL_RESULTS_SCORED'}) as run,
              redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*base, *day, '--recover-exact-numerics', *pin]), 0)
        self.assertEqual(run.call_args.kwargs['history_avx2_archive'], 'a' * 40)

    def test_probability_audit_with_fixed_recovery_requires_matching_archives_and_primary_only(self):
        base = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public',
                '--day', '2026-12-01', '--recover-exact-numerics', '--history-avx2-archive', 'a' * 40,
                '--probability-audit-output', '/private/audit.sealed.json']
        for pin, flags in (('a' * 40, []), ('b' * 40, ['--probability-audit-primary-only'])):
            with (self.subTest(pin=pin, flags=flags), patch.object(settle, 'run_settlement') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                settle.main([*base, '--probability-audit-archive', pin, *flags])
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={
                'state': 'DT_FIXED_ONE_PROBABILITY_AUDIT_SEALED'}) as run, redirect_stdout(StringIO())):
            self.assertEqual(settle.main([*base, '--probability-audit-archive', 'a' * 40,
                                          '--probability-audit-primary-only']), 0)
            self.assertEqual(run.call_args.kwargs['probability_audit_archive'],
                             run.call_args.kwargs['history_avx2_archive'])

    def test_probability_audit_reuses_exact_primary_recovery_on_the_same_archive(self):
        day, pin = '2026-12-01', 'a' * 40
        native = dict(exp_kernel='AVX512_SKX', blas_kernel='SkylakeX', blas_threads=4)
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            primary = object()
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c' * 40)),
                  patch.object(settle, '_preflight_fixed_profile_runtime', return_value=(primary, None)) as preflight,
                  patch('research.chatgpt_dt_r1.replay_numerics.numerical_runtime', return_value=native),
                  patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as unused_substitute,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b' * 40),
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore') as store,
                  patch.object(settle, '_lazy_back_trial'),
                  patch.object(settle, 'OfficialFeatureAudit'),
                  patch.object(settle, '_score_archived_day', return_value=dict(
                      registered_races=59, independently_timed_candidates=40, result_states={'VERIFIED_NORMAL': 17},
                      forecast_holds={}, forecast_replay_diagnostics={}, exact_numerical_replay={'matched': 22},
                      fixed_one_probability_audit={'state': 'SEALED', 'scored_races': 16, 'cipher_sha256': 'e'*64},
                      metrics={'private_test_marker': 'never published'})) as score):
                args = dict(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                            day=day, archived_day=True, recover_exact_numerics=True, history_avx2_archive=pin,
                            probability_audit_archive=pin, probability_audit_primary_only=True,
                            probability_audit_output=repo/'audit.sealed.json')
                result = settle.run_settlement(**args)
                preflight.assert_called_once_with(repo, day, 'c' * 40,
                                                  order_profile=False, require_pinned_python=True)
                lineage.assert_called_once_with(store.call_args.args[0], pin)
                self.assertEqual(store.call_args.kwargs['index_commit'], pin)
                self.assertIs(score.call_args.kwargs['exact_replay'], primary)
                self.assertEqual(score.call_args.kwargs['probability_audit'].keywords['context'],
                                 dict(day_jst=day, model_sha256=shadow.MODEL_SHA, result_archive_commit=pin,
                                      reader_code_commit='c' * 40, reader_run_id='123',
                                      replay_policy=settle.EXACT_PRIMARY_POLICY))
                self.assertIsNotNone(score.call_args.kwargs['probability_cold_controls'])
                unused_substitute.assert_not_called()
                self.assertEqual(result['forecast_archive_commit'], result['result_archive_commit'])
                self.assertEqual(result['result_archive_commit'], pin)
                self.assertEqual(result['fixed_one_probability_audit']['scored_races'], 16)
                self.assertNotIn('metrics', result)

    def test_history_avx2_checks_the_fixed_archive_and_uses_separate_recovery_workers(self):
        day, pin = '2026-12-01', 'a' * 40
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            current = object()
            primary, cold, back = object(), object(), object()
            paired_metrics = dict(predicted_evaluable=7)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c' * 40)),
                  patch.object(settle, '_preflight_fixed_profile_runtime', return_value=(primary, None)) as preflight,
                  patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery', side_effect=(cold, back)) as recovery,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)),
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b' * 40),
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore', return_value=current) as store,
                  patch.object(settle, '_lazy_back_trial'),
                  patch.object(settle, 'OfficialFeatureAudit'),
                  patch.object(settle, '_score_archived_day', return_value={'metrics': paired_metrics}) as score):
                args = dict(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                            day=day, archived_day=True, recover_exact_numerics=True, history_avx2_archive=pin)
                output = settle.run_settlement(**args)
                preflight.assert_called_once_with(repo, day, 'c' * 40,
                                                  order_profile=False, require_pinned_python=True)
                lineage.assert_called_once_with(store.call_args.args[0], pin)
                self.assertEqual(store.call_args.kwargs['index_commit'], pin)
                self.assertEqual(output['forecast_archive_commit'], pin)
                self.assertEqual(output['result_archive_commit'], pin)
                self.assertIs(score.call_args.kwargs['exact_replay'], primary)
                self.assertIs(score.call_args.kwargs['control_exact_replay'], cold)
                self.assertIs(score.call_args.kwargs['back_exact_replay'], back)
                self.assertEqual(recovery.call_args_list, [
                    call(repo, report_profiles=True, confirm_haswell_avx2=True, confirmed_role='no_history_control'),
                    call(repo, confirm_haswell_avx2=True, confirmed_role='back_study'),
                ])
                self.assertIsNone(score.call_args.kwargs['probability_cold_controls'])
                self.assertEqual(output['provider_source_requests'], 0)
                self.assertEqual(output['state_writes'], 0)

                store.reset_mock()
                score.reset_mock()
                preflight.return_value = None, dict(reason='CODEX_PROFILE_NATIVE_RUNTIME_CHANGED',
                                                   target_result_reads=0, scoring_runs=0)
                held = settle.run_settlement(**args)
                self.assertEqual(held['requested_archive_commit'], pin)
                self.assertEqual(held['target_result_reads'], 0)
                self.assertEqual(held['scoring_runs'], 0)
                store.assert_not_called()
                score.assert_not_called()

    def test_primary_pair_reports_replay_partitions_and_requires_a_common_official_result(self):
        day = '2026-11-30'
        for common in (0, 1):
            with self.subTest(common=common), TemporaryDirectory() as folder:
                repo = Path(folder)
                pair = dict(same_source_originals=3, official_scorable_pairs=common, formal_three_way_races=0)

                def archived_day(*args, codex_repo, exact_replay, codex_primary_controls,
                                 probability_audit, probability_cold_controls, **kwargs):
                    self.assertEqual(codex_repo, repo)
                    self.assertIs(exact_replay, recovery.return_value)
                    self.assertIsNone(probability_audit)
                    self.assertIsNone(probability_cold_controls)
                    codex_primary_controls.update(control_exact=1, control_absent=1, primary_replayed=1, encountered=2)
                    return dict(registered_races=5, independently_timed_candidates=4, owner_originals_replayed=3,
                                metrics=dict(paired_codex=pair), pdca={})

                with (patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}),
                      patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'a'*40)),
                      patch.object(settle.archive, '_cmd'),
                      patch.object(settle.records, 'fetch_partial_head', return_value='b'*40),
                      patch.object(settle.records, 'RecordStore'),
                      patch.object(shadow, 'load_frozen', return_value=(None, None)),
                      patch.object(settle, '_score_archived_day', side_effect=archived_day),
                      patch('research.chatgpt_dt_r1.replay_numerics.ExactReplayRecovery') as recovery):
                    result = settle.run_settlement(repo=repo, private_root=repo, owner_public_pem=None,
                        owner_private_pem=b'', day=day, archived_day=True, compare_codex_primary_only=True)
                self.assertEqual(result['schema'], settle.CODEX_PRIMARY_SCHEMA)
                self.assertEqual(result['state'], 'DT_CODEX_PRIMARY_PAIR_SCORED' if common else
                                 'HOLD_NO_VERIFIED_CODEX_PRIMARY_PAIR')
                self.assertEqual(result['exact_primary_comparison'], dict(
                    replay_policy='EXACT_PRIMARY_COLD_MARKET_HELD_V1',
                    primary=dict(independently_timed=4, replayed=3), no_history_control=dict(
                        exact_among_replayed_primary=1, absent_among_replayed_primary=1,
                        market_hash_held_among_replayed_primary=1, market_hash_mismatch_encountered=2,
                        market_hash_mismatch_primary_held=1, scored_pairs=0)))
                self.assertEqual(result['metrics']['paired_codex'], pair)
                self.assertNotIn('pdca', result)
                for key in ('state_writes', 'training_runs', 'new_forecasts', 'provider_source_requests',
                            'formal_three_way_races'):
                    self.assertEqual(result[key], 0)

    def test_prospective_half_lap_cli_requires_a_distinct_scope_and_real_pair(self):
        root = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        args = [*root, '--settle-prospective-order-half-lap', '--day', DAY, '--order-only-producer', '123']
        with (patch.object(settle, 'run_settlement') as run, redirect_stderr(StringIO()),
              self.assertRaises(SystemExit)):
            settle.main([*args, '--compare-order-half-lap'])
            run.assert_not_called()
        with patch.object(settle, 'run_settlement', return_value={
                'state': 'DT_ORDER_HALF_LAP_PROSPECTIVE_SCORED'}) as run, redirect_stdout(StringIO()):
            self.assertEqual(settle.main(args), 0)
            self.assertIs(run.call_args.kwargs['prospective_order_half_lap'], True)
        with patch.object(settle, 'run_settlement', return_value={
                'state': 'HOLD_NO_VERIFIED_PROSPECTIVE_HALF_LAP_PAIR'}), redirect_stdout(StringIO()):
            self.assertEqual(settle.main(args), 2)

    def test_order_half_lap_avx2_cli_requires_the_prospective_batch_and_full_archive_pin(self):
        root = ['--repo', '/repo', '--private-root', '/private', '--owner-public-pem', '/public']
        archived = ['--day', '2026-12-01', '--order-only-producer', '123']
        pin = 'a' * 40
        for extra in (archived + ['--order-half-lap-avx2-archive', pin],
                      archived + ['--settle-prospective-order-half-lap', '--order-half-lap-avx2-archive', 'a']):
            with (self.subTest(extra=extra), patch.object(settle, 'run_settlement') as run,
                  redirect_stderr(StringIO()), self.assertRaises(SystemExit)):
                settle.main(root + extra)
                run.assert_not_called()
        with (patch.object(settle, 'run_settlement', return_value={
                'state': 'DT_ORDER_HALF_LAP_PROSPECTIVE_SCORED'}) as run, redirect_stdout(StringIO())):
            self.assertEqual(settle.main(root + archived + ['--settle-prospective-order-half-lap',
                                                            '--order-half-lap-avx2-archive', pin]), 0)
            self.assertEqual(run.call_args.kwargs['order_half_lap_avx2_archive'], pin)

    def test_prospective_order_avx2_requires_the_measured_runtime_before_loading_the_pinned_archive(self):
        from research.chatgpt_dt_r1.replay_numerics import HASWELL_AVX2_RUNTIME

        day, pin = '2026-12-01', 'a' * 40
        with TemporaryDirectory() as folder:
            repo = Path(folder)
            args = dict(repo=repo, private_root=repo, owner_public_pem=None, owner_private_pem=b'',
                        day=day, archived_day=True, order_only_producer='123',
                        prospective_order_half_lap=True, order_half_lap_avx2_archive=pin)
            with (patch.dict(os.environ, {'GITHUB_RUN_ID': '456'}),
                  patch.object(settle.continuation, '_runtime', return_value=(repo, repo, day, b'', 'c' * 40)),
                  patch('research.chatgpt_dt_r1.replay_numerics.reported_runtime',
                        return_value=dict(HASWELL_AVX2_RUNTIME, blas_threads=1)) as native,
                  patch.object(shadow, 'load_frozen', return_value=(None, None)) as model,
                  patch.object(settle, 'GitHubEvidenceClient') as client,
                  patch.object(settle.archive, '_cmd'),
                  patch.object(settle.records, 'fetch_partial_head', return_value='b' * 40) as fetch,
                  patch.object(settle.records, '_check_archive_commit') as lineage,
                  patch.object(settle.records, 'RecordStore') as store,
                  patch.object(settle, '_score_order_only_day', return_value={
                      'order_half_lap_study': {'common_official_scorable': 1}}) as score):
                held = settle.run_settlement(**args)
                self.assertEqual(held['state'], 'HOLD_ORDER_HALF_LAP_AVX2_RUNTIME_UNVERIFIED')
                self.assertEqual(held['requested_archive_commit'], pin)
                self.assertEqual(held['target_result_reads'], 0)
                for unused in (model, client, fetch, lineage, store, score):
                    unused.assert_not_called()

                native.return_value = HASWELL_AVX2_RUNTIME
                out = settle.run_settlement(**args)
                lineage.assert_called_once_with(store.call_args.args[0], pin)
                self.assertEqual(store.call_args.kwargs['index_commit'], pin)
                self.assertIs(score.call_args.args[1], store.return_value)
                self.assertEqual(score.call_args.kwargs['producer_run'], '123')
                self.assertIs(score.call_args.kwargs['prospective_order_half_lap'], True)
                self.assertEqual(out['state'], 'DT_ORDER_HALF_LAP_PROSPECTIVE_SCORED')
                self.assertEqual(out['forecast_archive_commit'], out['result_archive_commit'])
                self.assertEqual(out['result_archive_commit'], pin)
                self.assertEqual(out['native_runtime'], HASWELL_AVX2_RUNTIME)

    def test_order_half_lap_report_scores_a_matched_subset_without_private_rows(self):
        one, two, three = RACES
        baseline = {rid: forecast(rid) for rid in RACES}
        timed = forecast(one)
        timed['trifectas'] = [dict(ticket, probability=.4 if i == 5 else .12)
                               for i, ticket in enumerate(timed['trifectas'])]
        assessments = {
            one: dict(forecast=timed, prior_timed_race_exposures=2,
                      prior_timed_rider_finish_exposures=3, features_changed=True),
            two: dict(hold='ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_CHANGED'),
            three: dict(forecast=forecast(three), prior_timed_race_exposures=0,
                        prior_timed_rider_finish_exposures=0, features_changed=False),
        }
        outcomes = [dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3],
                         input_sha256=baseline[rid]['input_sha256']) for rid in (one, two)]
        report = settle._order_half_lap_report(baseline, assessments, outcomes)
        self.assertEqual(report['scope'], 'AFTER_THE_FACT_ORDER_ONLY_OFFICIAL_HALF_LAP')
        self.assertEqual((report['backed_originals'], report['replayed_pairs'], report['common_official_scorable']),
                         (3, 2, 1))
        self.assertEqual(report['prior_timed_race_exposures'], 2)
        self.assertEqual(report['prior_timed_rider_finish_exposures'], 3)
        self.assertEqual(report['features_changed_races'], 1)
        self.assertEqual(report['trifecta_top_one_changed_races'], 1)
        self.assertEqual(report['holds'], {'ORDER_ONLY_REPLAY_HALF_LAP_HISTORY_CHANGED': 1})
        self.assertNotIn('paired_one_point', report)

        prospective = settle._order_half_lap_report(baseline, assessments, outcomes, prospectively_sealed=True)
        paired = prospective['paired_one_point']
        self.assertEqual((paired['baseline'], paired['comparison']), ('order_only_106', 'order_only_106_with_half_lap'))
        self.assertEqual(paired['interval_scope'], 'EXPLORATORY_NOMINAL_WILSON_RACES_UNCLUSTERED')
        self.assertEqual(paired['trifecta']['paired_races'], 1)
        self.assertEqual(paired['trifecta']['difference'], -1.0)
        self.assertGreater(paired['trifecta']['difference_ci95'][1], 0.0)
        self.assertEqual(paired['exacta']['paired_races'], 1)
        self.assertEqual(paired['exacta']['difference'], 0.0)
        public = json.dumps((report, prospective))
        for value in (*RACES, 'probability', 'cars', 'top3', 'slot_sha256'):
            self.assertNotIn(value, public)

    def test_phase_source_audit_preserves_only_verified_aggregate_field_shapes(self):
        rows = [dict(syaban=str(car), sensyuRegistNo=f'00000{car}',
                     markerText=mark, back=' Ｂ ' if car == 2 else '',
                     agari='12.0' if car != 2 else '-', hiddenName='synthetic rider', **{'raw key!': 'private'})
                for car, mark in enumerate(('Ｓ', 'ＨＢ', ''), 1)]
        del rows[-1]['markerText']
        rows[0]['rider000002'] = 'B'
        payload = dict(resultCd=0, tyakujyunItemSubData=rows)
        raw = ('<html><head><script src="/sp/static/js/SJ0326_v.js"></script>'
               '<script src="/sp/static/js/SJ0326_000002.js"></script></head><body>'
               "<script>var jsonData = {};jsonData['SJ0326'] = " + json.dumps(payload) +
               ';</script></body></html>').encode()
        final = dict(source_sha256=sha256(raw).hexdigest(), starters=[
            {'car': car, 'registration_id': f'00000{car}'} for car in range(1, 4)])
        audit = settle.OfficialPhaseFieldAudit()
        self.assertEqual(audit.add(raw, final), 2)
        audit.add(raw, dict(final, starters=[{'car': 1, 'registration_id': '123456'}]))
        report = audit.report()
        self.assertEqual((report['verified_result_shapes'], report['unverified_result_shapes']), (1, 1))
        self.assertEqual(report['result_view_scripts'], {'/sp/static/js/SJ0326_v.js': 1})
        self.assertEqual(report['marker_token_fields'], {'markerText': {'S': 1, 'H': 1, 'B': 1}, 'back': {'B': 1}})
        self.assertEqual(report['row_fields']['markerText'], 1)
        self.assertEqual(report['unlisted_marker_token_races'], {'B': 1})
        self.assertFalse(report['phase_semantics_verified'])
        self.assertEqual(report['native_observations']['back_leader_races'], 1)
        self.assertEqual(report['native_observations']['agari_timed_races'], 1)
        self.assertEqual(report['native_observations']['agari_timed_riders'], 2)
        self.assertNotIn('raw key!', str(report))
        self.assertNotIn('synthetic rider', str(report))
        self.assertNotIn('000002', str(report))

    def test_native_phase_binding_requires_exact_fields_and_unique_back_marker(self):
        audit = settle.OfficialPhaseFieldAudit()
        starters = [{'car': car, 'registration_id': f'00000{car}'} for car in range(1, 4)]

        def capture(marks, *, field='back', official_renderer=True):
            rows = [dict(syaban=str(car), sensyuRegistNo=f'00000{car}', **{field: mark})
                    for car, mark in enumerate(marks, 1)]
            payload = dict(resultCd=0, tyakujyunItemSubData=rows)
            source = '/sp/static/js/SJ0326_v.js' if official_renderer else '/sp/static/js/SJ0326_other.js'
            return (f'<html><head><script src="{source}"></script></head><body><script>var jsonData = {{}};'
                    "jsonData['SJ0326'] = " + json.dumps(payload) + ';</script></body></html>').encode()

        for raw in (capture(('B', 'B', '')), capture(('B', 'H', '')), capture(('B', '', ''), field='markerText'),
                    capture(('B', '', ''), official_renderer=False)):
            self.assertIsNone(audit.add(raw, dict(source_sha256=sha256(raw).hexdigest(), starters=starters)))
        self.assertIsNone(audit.add(capture(('B', '', '')), dict(source_sha256='0' * 64, starters=starters)))
        report = audit.report()
        self.assertEqual((report['verified_result_shapes'], report['unverified_result_shapes']), (4, 1))
        self.assertEqual(report['native_observations']['back_leader_races'], 0)
        raw = capture(('B', '', ''))
        self.assertEqual(audit.add(raw, dict(source_sha256=sha256(raw).hexdigest(), starters=starters)), 1)

    def test_phase_source_audit_failure_preserves_verified_normal_result(self):
        rid = RACES[0]
        original = {'cutoff_at': DAY + 'T02:00:00Z'}
        observed = DAY + 'T02:05:00Z'
        result = dict(race_id=rid, status='FINAL_NORMAL', refund_status='NONE', observed_at=observed,
            official_cutoff_at=original['cutoff_at'], winning_triples=[[1, 2, 3]],
            starters=[{'car': car} for car in (1, 2, 3)])
        store = SimpleNamespace(day=DAY, index=dict(originals={rid: original}, results={rid: [{'observed_at': observed}]}))

        def fail_audit(*_):
            raise RuntimeError('synthetic diagnostic failure')

        with patch.object(settle.records, '_replay_saved_result',
                          return_value=(None, {'official_result': result}, {'raw_result': b'fixture'})):
            row = settle._result_row(store, rid, b'', original, settle.clock(observed),
                                     phase_fields=SimpleNamespace(add=fail_audit))
        self.assertEqual(row, dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3]))

    def entries(self):
        return [dict(slot_sha256=shadow.slot(DAY, rid),
                     state=shadow.READY if i < 2 else 'HOLD',
                     reason=None if i < 2 else 'SAVED_ORIGINAL_MISSING',
                     clocks=dict(seal_started_at=DAY + 'T01:00:00Z', cutoff_at=DAY + 'T01:30:00Z'))
                for i,rid in enumerate(RACES)]

    def test_codex_pair_preserves_all_target_and_same_source_denominators(self):
        first, dt_only, codex_only = RACES
        outcomes = [dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3],
                         input_sha256='a' * 64) for rid in RACES]
        dt = {rid: forecast(rid) for rid in (first, dt_only)}
        codex = {rid: forecast(rid) for rid in (first, codex_only)}
        metrics = settle._score_codex_pair(dt, outcomes, codex, {first}, 2, {})
        self.assertEqual(metrics['registered_day'], 3)
        self.assertEqual(metrics['codex_all_targets']['evaluable'], 3)
        self.assertEqual(metrics['codex_all_targets']['predicted_evaluable'], 2)
        self.assertEqual(metrics['same_source_originals'], 1)
        self.assertEqual(metrics['official_scorable_pairs'], 1)
        self.assertEqual(metrics['common']['codex']['trifecta']['1'], 1)
        self.assertEqual(metrics['common']['dt_r1']['trifecta']['1'], 1)
        paired = metrics['paired_one_point']
        self.assertEqual((paired['baseline'], paired['comparison']), ('codex', 'dt_r1'))
        self.assertEqual(paired['trifecta']['paired_races'], 1)
        self.assertEqual(paired['exacta']['difference'], 0.)
        self.assertLess(paired['exacta']['difference_ci95'][0], 0.)
        self.assertGreater(paired['exacta']['difference_ci95'][1], 0.)
        self.assertNotIn('proper_scores', str(metrics))
        self.assertNotIn(first, str(metrics))

    def test_codex_cohort_joins_by_exact_dt_first_batch_before_opening_results(self):
        from research.chatgpt_dt_r1 import codex_future_candidate as candidate
        from scripts import keirin_codex_future_pair_replay as replay

        first, codex_only, held = RACES
        slot = {rid: shadow.slot(DAY, rid) for rid in RACES}
        metadata = {rid: {'source_version': index} for index, rid in enumerate(RACES)}
        source = SimpleNamespace(day=DAY, head='b' * 40, index={'originals': metadata, 'results': {codex_only: ['opaque result reference']}})
        entry = dict(bindings={'input_sha256': 'a' * 64}, clocks={'cutoff_at': DAY + 'T02:00:00Z'})
        dt_manifest = dict(summary={'reader_run_id': '10', 'source_archive_commit': source.head})
        manifest = dict(summary=dict(source_archive_commit=source.head, reader_run_id='11',
            dt_producer_run_id='10', dt_manifest_sha256=sha256(settle.codec._canonical(dt_manifest)).hexdigest()))
        cutoffs = {first: DAY + 'T02:00:00Z', codex_only: DAY + 'T02:15:00Z', held: DAY + 'T01:45:00Z'}
        retained = {slot[rid]: dict(manifest=manifest, entry=dict(entry, clocks={'cutoff_at': cutoffs[rid]}),
                                   cipher_path=slot[rid]) for rid in RACES}
        dt = {slot[first]: dict(manifest=dt_manifest, entry=entry)}
        seen = []
        recovery = Mock(profile_available=True)
        recovery.report.return_value = dict(attempted=1, matched=0)
        unavailable = Mock(profile_available=False)
        unavailable.report.return_value = dict(attempted=0, matched=0)

        def load(_, raw, saved_manifest, saved_source, rid, *args, read_forecast_evidence, probability_recovery=None):
            seen.append((rid, probability_recovery))
            self.assertIs(saved_manifest, manifest)
            self.assertIs(saved_source, source)
            if rid == held:
                raise replay.CodexReplayError('CODEX_REPLAY_DISTRIBUTION', 'SMALL_NUMERIC_DIFFERENCE')
            return dict(forecast(rid), **candidate.model_identity())

        with (patch.object(settle.batch_retention, 'read_retained_forecasts', return_value=retained),
              patch.object(settle, '_load_registry', return_value={'registered_race_ids': RACES}),
              patch.object(candidate, 'load_frozen', return_value=object()),
              patch.object(settle.archive, 'read_blob_bytes', return_value=b'cipher fixture'),
              patch.object(replay, 'replay_codex_original', side_effect=load),
              patch.object(settle, 'CODEX_PROFILE_BATCHES', {'11': 1})):
            score = settle._prepare_codex_pair(work=object(), current=source, private=b'', repo=object(), client=object(),
                slots={value: rid for rid, value in slot.items()}, dt_selected=dt, loaded={source.head: source},
                packet_cache={})
            for available_result in (held, codex_only):
                source.index['results'] = {available_result: ['opaque result reference']}
                retry_score = settle._prepare_codex_pair(
                    work=object(), current=source, private=b'', repo=object(), client=object(),
                    slots={value: rid for rid, value in slot.items()}, dt_selected=dt,
                    loaded={source.head: source}, packet_cache={}, probability_recovery=recovery)
            settle._prepare_codex_pair(
                work=object(), current=source, private=b'', repo=object(), client=object(),
                slots={value: rid for rid, value in slot.items()}, dt_selected=dt,
                loaded={source.head: source}, packet_cache={}, probability_recovery=unavailable)
            with self.assertRaisesRegex(settle.SettlementError, 'CODEX_PROFILE_COHORT_CHANGED'):
                settle._prepare_codex_pair(work=object(), current=source, private=b'', repo=object(), client=object(),
                    slots={value: rid for rid, value in slot.items()}, dt_selected=dt, loaded={source.head: source},
                    packet_cache={}, require_fixed_cohort=True)
        original_order = (first, codex_only, held)
        self.assertEqual(seen[:3], [(rid, None) for rid in original_order])
        self.assertEqual(seen[3:9], [(rid, recovery) for rid in (held, first, codex_only)] * 2)
        self.assertEqual(seen[9:], [(rid, unavailable) for rid in original_order])
        self.assertEqual(recovery.report.call_count, 2)
        outcomes = [dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3],
                         input_sha256='a' * 64) for rid in RACES]
        metrics = score({rid: forecast(rid) for rid in (first, codex_only)}, outcomes)
        self.assertEqual((metrics['codex_replayed'], metrics['official_scorable_pairs']), (2, 1))
        self.assertEqual(metrics['replay_holds'], {'CODEX_REPLAY_DISTRIBUTION': 1})
        self.assertEqual(metrics['replay_diagnostics'], {'SMALL_NUMERIC_DIFFERENCE': 1})
        self.assertNotIn(held, str(metrics))
        self.assertNotIn('exact_probability_replay', metrics)
        retried = retry_score({rid: forecast(rid) for rid in (first, codex_only)}, outcomes)
        self.assertEqual(retried.pop('exact_probability_replay'), {'attempted': 1, 'matched': 0})
        self.assertEqual(retried, metrics)

    def test_originals_before_results_and_holds_remain_in_denominator(self):
        events = []
        def load_forecast(entry, rid):
            events.append('forecast')
            if rid == RACES[1]:
                raise ValueError('replay mismatch')
            return forecast(rid)
        def result(rid):
            events.append('result')
            return dict(race_id=rid, day=DAY, top3=[1,2,3], result_status='VERIFIED_NORMAL')
        report = settle._score_registered(RACES, DAY, self.entries(),
            [shadow.slot(DAY,rid) for rid in RACES[:2]], {}, load_forecast, result)
        self.assertEqual(events, ['forecast','forecast','result','result','result'])
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['owner_originals_replayed'], 1)
        self.assertEqual(report['metrics']['evaluable'], 3)
        self.assertEqual(report['metrics']['predicted_evaluable'], 1)
        self.assertEqual(report['metrics']['trifecta']['1']['hits'], 1)
        self.assertAlmostEqual(report['metrics']['trifecta']['1']['all_target_rate'], 1/3)
        self.assertEqual(report['metrics']['trifecta']['1']['predicted_rate'], 1)
        self.assertEqual(report['forecast_holds'], {
            'SAVED_ORIGINAL_MISSING': 1, 'FORECAST_REPLAY_UNVERIFIED': 1})
        self.assertNotIn('proper_scores', report['metrics'])
        self.assertEqual(report['pdca'], {
            'fixed_trifecta_points': 4, 'placing_checked': 1, 'flow_checked': 0,
            'grade_counts': {'E': 1}})

    def test_replay_diagnostic_counts_do_not_admit_held_originals(self):
        def held_forecast(entry, rid):
            raise settle.SettlementError('FROZEN_FORECAST_REPLAY_CHANGED', 'SMALL_NUMERIC_DIFFERENCE')

        report = settle._score_registered(RACES, DAY, self.entries(),
            [shadow.slot(DAY, rid) for rid in RACES[:2]], {}, held_forecast,
            lambda rid: dict(race_id=rid, day=DAY, top3=[1, 2, 3], result_status='VERIFIED_NORMAL'))
        self.assertEqual(report['owner_originals_replayed'], 0)
        self.assertEqual(report['forecast_holds'], {
            'FROZEN_FORECAST_REPLAY_CHANGED': 2, 'SAVED_ORIGINAL_MISSING': 1})
        self.assertEqual(report['forecast_replay_diagnostics'], {'SMALL_NUMERIC_DIFFERENCE': 2})
        self.assertEqual(report['metrics']['predicted_evaluable'], 0)
        self.assertNotIn(RACES[0], str(report))

    def late_slots(self):
        return {shadow.slot(DAY, rid): 'SERVER_READBACK_AFTER_T15' for rid in RACES[:2]}

    def test_late_reader_and_missing_original_are_distinct_registered_holds(self):
        report = settle._score_registered(RACES, DAY, self.entries(), [], self.late_slots(),
            lambda e,r: self.fail('late forecast opened'),
            lambda r: dict(race_id=r, day=DAY, result_status='MISSING_SAVED_RESULT'))
        self.assertEqual(report['registered_races'], 3)
        self.assertEqual(report['forecast_holds'], {
            'SERVER_READBACK_AFTER_T15': 2, 'SAVED_ORIGINAL_MISSING': 1})
        self.assertEqual(sum(report['forecast_holds'].values()), report['registered_races'])

    def test_nowhere_to_replay_is_distinct_from_missing_official_result(self):
        store = SimpleNamespace(day=DAY, index=dict(originals={RACES[0]: {}}, results={}))
        self.assertEqual(settle._result_row(store, RACES[0], b'', None, None)['result_status'],
                         'MISSING_SAVED_RESULT')
        self.assertEqual(settle._result_row(store, RACES[1], b'', None, None)['result_status'],
                         'NO_SAVED_OFFICIAL_ORIGINAL')

    def test_unverified_latest_revision_never_falls_back(self):
        original = {'original': 1}
        old = {'revision': 1, 'observed_at': DAY + 'T02:00:00Z'}
        latest = {'revision': 2, 'observed_at': DAY + 'T03:00:00Z'}
        store = SimpleNamespace(day=DAY, index=dict(
            originals={RACES[0]: original}, results={RACES[0]: [old, latest]}))
        seen = []

        def replay(saved_store, saved_original, meta, private):
            seen.append(meta)
            raise ValueError('untrusted revision detail')

        with patch.object(settle.records, '_replay_saved_result', side_effect=replay):
            row = settle._result_row(store, RACES[0], b'', original, None)
        self.assertEqual(row['result_status'], 'RESULT_REPLAY_UNVERIFIED')
        self.assertEqual(row['result_hold_reason'], 'OFFICIAL_RESULT_REPLAY_FAILED')
        self.assertEqual(seen, [latest])
        self.assertNotIn('top3', row)

    def test_result_replay_reuses_existing_safe_failure_classification(self):
        original = {'original': 1}
        latest = {'observed_at': DAY + 'T03:00:00Z'}
        store = SimpleNamespace(day=DAY, index=dict(
            originals={RACES[0]: original}, results={RACES[0]: [latest]}))
        with patch.object(settle.records, '_replay_saved_result',
                          side_effect=ValueError('OFFICIAL_SP_RECORD_SAVED_RESULT_NOT_REPRODUCIBLE')):
            row = settle._result_row(store, RACES[0], b'', original, None)
        self.assertEqual(row['result_hold_reason'], 'SAVED_SCORE_REPLAY_HELD')

    def test_out_of_order_result_revisions_are_held_before_opening_any_result(self):
        original = {'original': 1}
        newer = {'observed_at': DAY + 'T03:00:00Z'}
        older = {'observed_at': DAY + 'T02:00:00Z'}
        store = SimpleNamespace(day=DAY, index=dict(
            originals={RACES[0]: original}, results={RACES[0]: [newer, older]}))
        with patch.object(settle.records, '_replay_saved_result',
                          side_effect=AssertionError('Unordered revisions must not be opened')) as replay:
            row = settle._result_row(store, RACES[0], b'', original, None)
        self.assertEqual(row['result_status'], 'RESULT_REPLAY_UNVERIFIED')
        self.assertEqual(row['result_hold_reason'], 'RESULT_REVISION_ORDER_UNVERIFIED')
        replay.assert_not_called()

    def test_official_precutoff_cancellation_is_neutral_but_early_finish_is_held(self):
        rid = RACES[0]
        original = {'cutoff_at': DAY + 'T03:00:00Z'}
        revision = {'observed_at': DAY + 'T02:55:00Z'}
        store = SimpleNamespace(day=DAY, index=dict(originals={rid: original}, results={rid: [revision]}))
        final = dict(race_id=rid, official_cutoff_at=original['cutoff_at'],
                     observed_at=DAY + 'T02:50:00Z')
        for status, refund, expected in (
            ('CANCELLED', 'FULL', 'OFFICIAL_CANCELLED'),
            ('FINAL_NORMAL', 'NONE', 'RESULT_REPLAY_UNVERIFIED'),
        ):
            with self.subTest(status=status), patch.object(settle.records, '_replay_saved_result',
                    return_value=(None, {'official_result': dict(final, status=status, refund_status=refund)}, None)):
                row = settle._result_row(store, rid, b'', original, settle.clock(DAY + 'T02:59:00Z'))
            self.assertEqual(row['result_status'], expected)
            self.assertNotIn('top3', row)

    def test_pending_result_does_not_become_miss(self):
        report = settle._score_registered(RACES, DAY, self.entries(), [], self.late_slots(),
            lambda e,r: self.fail('late forecast opened'),
            lambda r: dict(race_id=r,day=DAY,result_status='MISSING_SAVED_RESULT'))
        self.assertEqual(report['metrics']['evaluable'], 0)
        self.assertIsNone(report['metrics']['trifecta']['1']['all_target_rate'])

    def test_duplicate_or_held_slot_cannot_be_admitted(self):
        one = shadow.slot(DAY,RACES[0])
        for eligible in ([one,one],[shadow.slot(DAY,RACES[2])],['f'*64]):
            with self.subTest(eligible=eligible), self.assertRaisesRegex(ValueError, 'REGISTRY_SLOT_MISMATCH'):
                settle._score_registered(RACES,DAY,self.entries(),eligible,{},
                    lambda e,r:self.fail('invalid forecast opened'),
                    lambda r:self.fail('invalid result opened'))

    def test_wrong_result_identity_stops_scoring(self):
        with self.assertRaisesRegex(ValueError, 'RESULT_IDENTITY'):
            settle._score_registered(RACES,DAY,self.entries(),[],self.late_slots(),
                lambda e,r:self.fail('unexpected forecast'),
                lambda r:dict(race_id='different',day=DAY,result_status='MISSING_SAVED_RESULT'))

    def test_back_study_uses_matched_arms_without_probabilities_or_extra_results(self):
        arms = {}
        def forecast_loader(entry, rid):
            controls = {name: forecast(rid) for name in ('back_mixture', 'direct')}
            if rid == RACES[0]:
                controls['direct']['trifectas'][0]['probability'] = 0.
                controls['direct']['trifectas'][1]['probability'] = 1/3
                controls['back_mixture']['back_leader_top1'] = 2
            arms[rid] = controls
            return forecast(rid)

        def outcome(rid):
            if rid == RACES[1]:
                return dict(race_id=rid, day=DAY, result_status='MISSING_SAVED_RESULT')
            return dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3], back_leader_car=2)

        report = settle._score_registered(RACES, DAY, self.entries(),
            [shadow.slot(DAY, rid) for rid in RACES[:2]], {}, forecast_loader, outcome, back_pairs=arms)
        paired = report['metrics']['paired_back']
        self.assertEqual((paired['registered_day'], paired['retained_pairs'], paired['official_scorable_pairs']),
                         (3, 2, 1))
        self.assertEqual(paired['back_leader_observations'], 1)
        self.assertEqual(paired['back_leader_top1'], {'evaluable': 1, 'hits': None})
        self.assertNotIn('back_leader_car', str(report))
        self.assertEqual(paired['back_mixture']['trifecta']['1'], 1)
        self.assertEqual(paired['direct']['trifecta']['1'], 0)
        self.assertEqual(paired['direct']['exacta']['1'], 1)
        self.assertEqual(set(paired['direct']), {'trifecta', 'exacta'})
        one_point = paired['paired_one_point']
        self.assertEqual((one_point['baseline'], one_point['comparison']), ('direct', 'back_mixture'))
        self.assertEqual(one_point['trifecta']['paired_races'], 1)
        self.assertEqual(one_point['trifecta']['difference'], 1.)
        self.assertEqual(one_point['exacta']['difference'], 0.)
        self.assertLess(one_point['trifecta']['difference_ci95'][0], 0.)
        self.assertNotIn('probability', str(paired))
        self.assertNotIn(RACES[0], str(paired))

    def test_back_hits_publish_only_for_a_closed_nonrevealing_cohort(self):
        races = [f'2026112824{race:02d}' for race in range(1, 5)]
        admitted = {rid: forecast(rid) for rid in races}
        back_pairs = {rid: {name: forecast(rid) for name in settle.BACK_ARMS} for rid in races}
        outcomes = [dict(race_id=rid, day=DAY, input_sha256=admitted[rid]['input_sha256'],
                         result_status='VERIFIED_NORMAL', top3=[1, 2, 3], back_leader_car=2) for rid in races]
        for rid in races:
            back_pairs[rid]['back_mixture']['back_leader_top1'] = 2 if rid in races[:2] else 1
        def score(day_closed):
            return settle._score_back_pairs(admitted, outcomes, back_pairs, {}, day_closed=day_closed)

        self.assertEqual(score(False)['back_leader_top1'], {'evaluable': 4, 'hits': None})
        self.assertEqual(score(True)['back_leader_top1'], {'evaluable': 4, 'hits': 2})
        outcomes[-1] = dict(race_id=races[-1], day=DAY, result_status='MISSING_SAVED_RESULT')
        self.assertEqual(score(True)['back_leader_top1'], {'evaluable': 3, 'hits': None})

    def test_back_replay_hold_keeps_the_frozen_result(self):
        rid = RACES[0]
        report = settle._score_registered(RACES, DAY, self.entries(), [shadow.slot(DAY, rid)],
            {shadow.slot(DAY, RACES[1]): 'SERVER_READBACK_AFTER_T15'},
            lambda entry, race: forecast(race),
            lambda race: dict(race_id=race, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3]),
            back_holds={rid: 'BACK_STUDY_RESTORE_UNVERIFIED'})
        self.assertEqual(report['owner_originals_replayed'], 1)
        self.assertEqual(report['metrics']['trifecta']['1']['hits'], 1)
        paired = report['metrics']['paired_back']
        self.assertEqual((paired['registered_day'], paired['retained_pairs'], paired['official_scorable_pairs']),
                         (3, 0, 0))
        self.assertEqual(paired['replay_holds'], {'BACK_STUDY_RESTORE_UNVERIFIED': 1})
        self.assertEqual(paired['paired_one_point']['trifecta'],
                         dict(paired_races=0, difference=None, difference_ci95=None))

    def test_profile_study_failure_preserves_the_authenticated_original_score(self):
        rid = RACES[0]
        def failed_profile_report(*_):
            raise RuntimeError('private fixture scoring error')

        report = settle._score_registered(RACES, DAY, self.entries(), [shadow.slot(DAY, rid)],
            {shadow.slot(DAY, RACES[1]): 'SERVER_READBACK_AFTER_T15'},
            lambda entry, race: forecast(race),
            lambda race: dict(race_id=race, day=DAY, result_status='VERIFIED_NORMAL', top3=[1, 2, 3]),
            personal_report=failed_profile_report)
        self.assertEqual(report['metrics']['trifecta']['1']['hits'], 1)
        self.assertEqual(report['metrics']['personal_history_study'],
            dict(state='HOLD_PROFILE_STUDY_SCORING_UNVERIFIED', prospectively_sealed=False))

    def test_sealed_profile_scoring_failure_preserves_frozen_and_back_scores(self):
        rid = RACES[0]
        approved = [shadow.slot(DAY, r) for r in RACES[:2]]

        def result(race):
            return dict(race_id=race, day=DAY, top3=[1, 2, 3], result_status='VERIFIED_NORMAL')

        with patch.object(settle, '_score_personal_pairs', side_effect=RuntimeError('synthetic scorer failure')):
            report = settle._score_registered(RACES, DAY, self.entries(), approved, {}, lambda _, r: forecast(r),
                result, back_pairs={rid: {name: forecast(rid) for name in settle.BACK_ARMS}},
                personal_pairs={rid: dict(forecast(rid), used_finishes=1)})
        self.assertEqual(report['metrics']['trifecta']['1']['hits'], 2)
        self.assertEqual(report['metrics']['paired_back']['official_scorable_pairs'], 1)
        self.assertEqual(report['metrics']['paired_personal_history'],
                         {'state': 'HOLD_PERSONAL_STUDY_SCORING_UNVERIFIED'})

    def test_encrypted_back_pair_replays_with_or_without_the_two_history_studies(self):
        from research.chatgpt_dt_r1 import official_personal_history as profiles
        from research.chatgpt_dt_r1 import test_back_official_shadow as back_fixtures
        from research.chatgpt_dt_r1.replay_numerics import OrderNumericalProbe
        from tests import test_keirin_dt_r1_future_shadow as shadow_fixtures

        def profile(_, target, *, prediction_at):
            return dict(status='READY', policy=profiles.POLICY, proof_sha256='e' * 64, events=[dict(
                identity_key=target['riders'][0]['identity_key'], race_id='203001059801', rank=1,
                field_size=7, source_sha256='f' * 64, published_at='2030-01-05T04:00:00+00:00')])

        back_fixtures.BackOfficialShadowTests.setUpClass()
        back = back_fixtures.BackOfficialShadowTests()
        back.setUp()
        self.addCleanup(back.doCleanups)
        shadow_fixtures.FutureShadowTests.setUpClass()
        for warm, personal in ((False, False), (True, False), (True, True)):
            with self.subTest(warm=warm, personal=personal):
                fixture = shadow_fixtures.FutureShadowTests()
                fixture.setUp()
                try:
                    prior = SimpleNamespace(arguments=lambda *_: dict(history_records=[back.history],
                                                              history_verifier=back.official.verifier))
                    extra = patch.object(profiles, 'profile_finishes', side_effect=profile) if personal else nullcontext()
                    with (
                        patch.object(settle.codec.storage, 'PINNED_OWNER_SPKI_SHA256', back.candidate.owner_pin),
                        back.restored() as trial,
                        patch.object(settle.codec.storage, 'PINNED_OWNER_SPKI_SHA256', fixture.pin),
                        extra,
                    ):
                        fixture.produce(official_history=prior if warm else None, back_trial=trial,
                                        compare_personal_history=personal)
                        manifest = fixture.manifest()
                        entry = next(row for row in manifest['entries'] if row['state'] == shadow.READY)
                        sealed = (fixture.output / entry['cipher']['file']).read_bytes()
                        saved = settle.codec.decrypt_evidence(sealed, fixture.private)
                        material = saved['shared_material']
                        if personal:
                            self.assertEqual(material['schema'], shadow.PERSONAL_STUDY_MATERIAL_SCHEMA)
                            material = material['frozen_material']
                        self.assertEqual(material['schema'], shadow.BACK_STUDY_MATERIAL_SCHEMA)
                        self.assertEqual('no_history_control' in material, warm)
                        trained, venues = shadow.load_frozen(shadow_fixtures.ROOT)
                        pairs, controls, personal_pairs = {}, {}, {}
                        probe = OrderNumericalProbe(shadow_fixtures.ROOT) if warm and not personal else None
                        with (patch.object(settle, 'OfficialHistory', return_value=prior) as source,
                              patch.object(settle.records, 'admit_original',
                                           wraps=settle.records.admit_original) as admit):
                            replayed = settle._forecast_from_original(entry, sealed, manifest,
                                fixture.store, fixture.rid, fixture.private, trained, venues, object(), {},
                                history_controls=controls, back_trial=lambda: trial, back_pairs=pairs,
                                personal_pairs=personal_pairs, numerical_probe=probe,
                                read_forecast_evidence=settle.codec.verified_evidence_reader(fixture.private))
                        self.assertEqual(replayed, saved['forecast'])
                        self.assertEqual(admit.call_count, 2)
                        if probe is not None:
                            self.assertEqual(probe.report()['profiles']['default']['expected_matches'], 1)
                        self.assertEqual(source.call_count, int(warm))
                        self.assertEqual(bool(controls), warm)
                        self.assertEqual(bool(personal_pairs), personal)
                        self.assertEqual(set(pairs[fixture.rid]), {'back_mixture', 'direct'})
                        self.assertEqual(pairs[fixture.rid]['direct']['input_sha256'], replayed['input_sha256'])
                        self.assertIn(pairs[fixture.rid]['back_mixture']['back_leader_top1'],
                                      [rider['car'] for rider in saved['forecast']['riders']])
                        if probe is not None:
                            self._check_exact_numeric_recovery(fixture, entry, sealed, manifest, prior,
                                                               trained, venues, trial, saved['forecast'])
                            self._check_back_numeric_recovery(fixture, entry, sealed, manifest, prior,
                                                              trained, venues, trial, saved['forecast'])
                        tampered = deepcopy(entry)
                        if personal:
                            material['back_study']['back_leader_estimate']['estimate_sha256'] = '0' * 64
                        else:
                            material['back_study']['arms']['direct']['distribution_sha256'] = '0' * 64
                        tampered['bindings']['shared_material_sha256'] = settle.digest(saved['shared_material'])
                        altered = settle.codec.seal_evidence(settle.records.wire(saved), fixture.public, fixture.day,
                                                             entry['clocks']['seal_started_at'])
                        tampered['cipher']['sha256'] = sha256(altered).hexdigest()
                        pairs.clear()
                        controls.clear()
                        personal_pairs.clear()
                        study_holds = {}
                        with patch.object(settle, 'OfficialHistory', return_value=prior):
                            verified = settle._forecast_from_original(tampered, altered, manifest, fixture.store,
                                fixture.rid, fixture.private, trained, venues, object(), {}, history_controls=controls,
                                back_trial=lambda: trial, back_pairs=pairs, back_holds=study_holds,
                                personal_pairs=personal_pairs)
                        self.assertEqual(verified, replayed)
                        self.assertFalse(pairs)
                        self.assertEqual(bool(controls), warm)
                        self.assertEqual(bool(personal_pairs), personal)
                        self.assertEqual(study_holds, {fixture.rid: 'BACK_STUDY_MATERIAL_CHANGED'})
                        controls.clear()
                        study_holds.clear()
                        with patch.object(settle, 'OfficialHistory', return_value=prior):
                            verified = settle._forecast_from_original(entry, sealed, manifest, fixture.store,
                                fixture.rid, fixture.private, trained, venues, object(), {}, history_controls=controls,
                                back_trial=None, back_pairs=pairs, back_holds=study_holds)
                        self.assertEqual(verified, replayed)
                        self.assertEqual(bool(controls), warm)
                        self.assertEqual(study_holds, {fixture.rid: 'BACK_STUDY_RESTORE_UNVERIFIED'})
                finally:
                    fixture.doCleanups()

    def _check_back_numeric_recovery(self, fixture, entry, sealed, manifest, prior,
                                     trained, venues, trial, saved):
        native = shadow._back_study_pair
        original = []
        static_change = False

        def drift(*args, **kwargs):
            pair = native(*args, **kwargs)
            original[:] = [deepcopy(pair)]
            if static_change:
                pair['candidate']['archive_commit'] = 'f' * 40
            else:
                ticket = pair['arms']['direct']['trifectas'][0]
                ticket['probability'] = nextafter(ticket['probability'], inf)
            return pair

        def exact_back(request, *, matches):
            self.assertEqual(request['target']['race_id'], fixture.rid)
            self.assertTrue(matches(original[0]))
            return original[0]

        def replay(recovery):
            pairs, holds = {}, {}
            diagnostics = {'primary_native': Counter(), 'primary_alternate': Counter()}
            self.assertEqual(settle._forecast_from_original(entry, sealed, manifest, fixture.store, fixture.rid,
                fixture.private, trained, venues, object(), {}, back_trial=lambda: trial,
                back_pairs=pairs, back_holds=holds, back_exact_replay=recovery,
                back_numeric_diagnostics=diagnostics), saved)
            return pairs, holds, diagnostics

        with (patch.object(settle, 'OfficialHistory', return_value=prior),
              patch.object(shadow, '_back_study_pair', side_effect=drift)):
            recovery = SimpleNamespace(recover_back_pair=Mock(side_effect=exact_back))
            pairs, holds, diagnostics = replay(recovery)
            self.assertEqual(set(pairs), {fixture.rid})
            self.assertFalse(holds)
            self.assertEqual(diagnostics['primary_native'], {'numeric_fields_changed': 1, 'alternate_exact': 1})
            recovery.recover_back_pair.assert_called_once()

            recovery.recover_back_pair.reset_mock()
            recovery.recover_back_pair.side_effect = None
            recovery.recover_back_pair.return_value = {'status': 'READY'}
            pairs, holds, diagnostics = replay(recovery)
            self.assertFalse(pairs)
            self.assertEqual(holds, {fixture.rid: 'BACK_STUDY_MATERIAL_CHANGED'})
            self.assertEqual(diagnostics['primary_native'], {'numeric_fields_changed': 1})
            recovery.recover_back_pair.assert_called_once()

            static_change = True
            recovery.recover_back_pair.reset_mock()
            pairs, holds, diagnostics = replay(recovery)
            self.assertFalse(pairs)
            self.assertEqual(holds, {fixture.rid: 'BACK_STUDY_MATERIAL_CHANGED'})
            self.assertEqual(diagnostics['primary_native'], {'fixed_material_changed': 1})
            recovery.recover_back_pair.assert_not_called()

    def _check_exact_numeric_recovery(self, fixture, entry, sealed, manifest, prior,
                                      trained, venues, trial, saved):
        predict = settle.forecast_row

        def drift(model, row, **kwargs):
            result = predict(model, row, **kwargs)
            first = result['trifectas'][0]
            first['probability'] = nextafter(first['probability'], inf)
            return result

        def exact_candidate(model, row, *, role, prediction_started_at, prediction_at, matches):
            recovered = (saved if role == 'forecast'
                         else predict(model, row, prediction_at=prediction_started_at))
            self.assertTrue(matches(recovered))
            return recovered

        def replay(recovery, **kwargs):
            return settle._forecast_from_original(entry, sealed, manifest, fixture.store, fixture.rid,
                fixture.private, trained, venues, object(), {}, back_trial=lambda: trial,
                exact_replay=recovery, **kwargs)

        with (patch.object(settle, 'OfficialHistory', return_value=prior),
              patch.object(settle, 'forecast_row', side_effect=drift),
              patch.object(shadow, 'forecast_row', side_effect=drift)):
            recovery = SimpleNamespace(recover=Mock(side_effect=exact_candidate))
            pairs, controls = {}, {}
            self.assertEqual(replay(recovery, history_controls=controls, back_pairs=pairs), saved)
            self.assertEqual([call.kwargs['role'] for call in recovery.recover.call_args_list],
                             ['no_history_control', 'forecast'])
            self.assertEqual(set(pairs), {fixture.rid})
            self.assertEqual(set(controls), {fixture.rid})

            primary = SimpleNamespace(recover=Mock(side_effect=exact_candidate))
            cold = SimpleNamespace(recover=Mock(side_effect=exact_candidate))
            controls.clear()
            self.assertEqual(replay(primary, control_exact_replay=cold, history_controls=controls), saved)
            self.assertEqual([call.kwargs['role'] for call in primary.recover.call_args_list], ['forecast'])
            self.assertEqual([call.kwargs['role'] for call in cold.recover.call_args_list], ['no_history_control'])
            self.assertEqual(set(controls), {fixture.rid})
            primary.recover.reset_mock()
            cold.recover.side_effect = None
            cold.recover.return_value = dict(saved, status='HOLD')
            with self.assertRaisesRegex(settle.SettlementError, 'FEATURE_OR_SOURCE_REPLAY_CHANGED'):
                replay(primary, control_exact_replay=cold)
            primary.recover.assert_not_called()

            false_match = SimpleNamespace(recover=Mock(return_value=dict(saved, status='HOLD')))
            with self.assertRaisesRegex(settle.SettlementError, 'FEATURE_OR_SOURCE_REPLAY_CHANGED'):
                replay(false_match)

        with (patch.object(settle, 'OfficialHistory', return_value=prior),
              patch.object(shadow, 'forecast_row', side_effect=drift)):
            with self.assertRaisesRegex(settle.SettlementError, 'FEATURE_OR_SOURCE_REPLAY_CHANGED'):
                replay(None)
            holds, controls, pairs = Counter(), {}, {}
            recovery = SimpleNamespace(recover=Mock())
            self.assertEqual(replay(recovery, primary_cold_controls=holds,
                                   history_controls=controls, back_pairs=pairs), saved)
            self.assertEqual(dict(holds), {'encountered': 1, 'primary_replayed': 1})
            self.assertEqual((controls, pairs), ({}, {}))
            recovery.recover.assert_not_called()

            counts = Counter()
            self.assertEqual(replay(recovery, primary_cold_controls=Counter(), primary_numerical_counts=counts), saved)
            self.assertEqual(dict(counts), {'cold_market_hash_held': 1, 'native_exact': 1})

            holds.clear()
            recovery.recover.return_value = None
            counts.clear()
            with patch.object(settle, 'forecast_row', side_effect=drift):
                with self.assertRaisesRegex(settle.SettlementError, 'FROZEN_FORECAST_REPLAY_CHANGED'):
                    replay(recovery, primary_cold_controls=holds, primary_numerical_counts=counts)
            self.assertEqual(dict(holds), {'encountered': 1})
            self.assertEqual(dict(counts), {'cold_market_hash_held': 1})
            self.assertEqual([call.kwargs['role'] for call in recovery.recover.call_args_list], ['forecast'])

            holds.clear()
            different_distribution = deepcopy(saved)
            first = different_distribution['trifectas'][0]
            first['probability'] = nextafter(first['probability'], inf)
            recovery.recover = Mock(return_value=different_distribution)
            with (patch.object(settle, 'forecast_row', side_effect=drift),
                  self.assertRaisesRegex(settle.SettlementError, 'FROZEN_FORECAST_REPLAY_CHANGED')):
                replay(recovery, primary_cold_controls=holds)
            self.assertEqual(dict(holds), {'encountered': 1})

            holds.clear()
            recovery.recover = Mock(side_effect=exact_candidate)
            with patch.object(settle, 'forecast_row', side_effect=drift):
                self.assertEqual(replay(recovery, primary_cold_controls=holds), saved)
            self.assertEqual(dict(holds), {'encountered': 1, 'primary_replayed': 1})
            self.assertEqual([call.kwargs['role'] for call in recovery.recover.call_args_list], ['forecast'])

        retained = settle.codec.decrypt_evidence(sealed, fixture.private)
        for kind in ('different_projection', 'invalid_auxiliary_digest', 'different_auxiliary_ranking'):
            with self.subTest(kind=kind):
                payload = deepcopy(retained)
                shared = payload['shared_material']
                if kind == 'different_projection':
                    shared['source_projection_sha256'] = '0' * 64
                if kind == 'invalid_auxiliary_digest':
                    shared['no_history_control']['markets_sha256'] = 'malformed'
                if kind == 'different_auxiliary_ranking':
                    shared['no_history_control']['trifecta_top12'].reverse()
                modified = settle.codec.seal_evidence(payload, fixture.public, fixture.day,
                                                       entry['clocks']['seal_started_at'])
                manifest_entry = deepcopy(entry)
                manifest_entry['cipher']['sha256'] = sha256(modified).hexdigest()
                manifest_entry['bindings']['shared_material_sha256'] = settle.digest(shared)
                holds = Counter()
                with (patch.object(settle, 'OfficialHistory', return_value=prior),
                      patch.object(shadow, 'forecast_row', side_effect=drift),
                      self.assertRaisesRegex(settle.SettlementError, 'FEATURE_OR_SOURCE_REPLAY_CHANGED')):
                    settle._forecast_from_original(manifest_entry, modified, manifest, fixture.store,
                        fixture.rid, fixture.private, trained, venues, object(), {}, primary_cold_controls=holds)
                self.assertFalse(holds)

        def change_cold_features(model, row, **kwargs):
            return dict(predict(model, row, **kwargs), feature_input_sha256='0' * 64)

        with (patch.object(settle, 'OfficialHistory', return_value=prior),
              patch.object(shadow, 'forecast_row', side_effect=change_cold_features)):
            holds = Counter()
            with self.assertRaisesRegex(settle.SettlementError, 'FEATURE_OR_SOURCE_REPLAY_CHANGED'):
                replay(None, primary_cold_controls=holds)
            self.assertFalse(holds)

        def changed_metadata(model, row, **kwargs):
            return dict(predict(model, row, **kwargs), confidence={'label': 'CHANGED'})

        with (patch.object(settle, 'OfficialHistory', return_value=prior),
              patch.object(settle, 'forecast_row', side_effect=changed_metadata),
              patch.object(shadow, 'forecast_row', side_effect=drift)):
            recovery = SimpleNamespace(recover=Mock())
            holds = Counter()
            with self.assertRaisesRegex(settle.SettlementError, 'FROZEN_FORECAST_REPLAY_CHANGED'):
                replay(recovery, primary_cold_controls=holds)
            recovery.recover.assert_not_called()
            self.assertEqual(dict(holds), {'encountered': 1})

    def test_back_restore_is_lazy_once_even_after_a_failed_restore(self):
        for fails in (False, True):
            with self.subTest(fails=fails), ExitStack() as stack:
                cleanup = []
                trial = lambda: 'fixture'

                @contextmanager
                def restore(*_args, **_kwargs):
                    if fails:
                        raise ValueError('fixture')
                    yield trial
                    cleanup.append(True)

                with patch.object(settle.back_official_shadow, 'restored_candidate', side_effect=restore) as call:
                    lazy = settle._lazy_back_trial(stack, '/repo', '/private', b'fixture')
                    call.assert_not_called()
                    if fails:
                        with self.assertRaisesRegex(ValueError, 'fixture'):
                            lazy()
                        with self.assertRaisesRegex(settle.SettlementError, 'BACK_STUDY_RESTORE_UNVERIFIED'):
                            lazy()
                    else:
                        self.assertIs(lazy(), trial)
                        self.assertIs(lazy(), trial)
                    call.assert_called_once_with(Path('/repo') / settle.BACK_RECEIPT, '/private',
                                                 owner_private_pem=b'fixture')
                stack.close()
                self.assertEqual(cleanup, [] if fails else [True])

    def test_archived_day_combines_first_slots_and_keeps_latest_registered_denominator(self):
        legacy_rid, later_rid, hold_rid = RACES
        added_rid = '202611282404'
        legacy_slot, later_slot, hold_slot = [shadow.slot(DAY, rid) for rid in RACES]
        registry_meta = dict(cipher_sha256='a'*64, evidence_sha256='b'*64)
        def store(head, race_ids, original_ids, *, complete=True):
            return SimpleNamespace(day=DAY, head=head,
                index=dict(registry=registry_meta, originals={rid: {'source': rid,
                    'evidence_sha256': sha256(rid.encode()).hexdigest()} for rid in original_ids}),
                read=lambda *_: dict(event_day=DAY, registered_race_ids=race_ids,
                                     day_inventory_complete=complete, missing_venues=[] if complete else ['98']))
        old = store(settle.PARENT, RACES, RACES[:1])
        later = store('c'*40, RACES, RACES[:2])
        current = store('d'*40, [*RACES, added_rid], RACES)
        current.repo = Path('/reader')
        current.index['results'] = {
            legacy_rid: [{'evidence_sha256': 'a'*64}, {'evidence_sha256': 'b'*64}],
            later_rid: [{'evidence_sha256': 'c'*64}],
            hold_rid: [],
        }
        def batch(source, ready):
            entries = [dict(entry, state=shadow.READY if entry['slot_sha256'] in ready else 'HOLD')
                       for entry in self.entries()]
            return dict(summary=dict(source_archive_commit=source.head, day_jst=DAY, reader_run_id=source.head),
                        registry=registry_meta, entries=entries)
        old_manifest = batch(old, [legacy_slot])
        old_manifest['entries'][0]['cipher'] = {'file': 'first.sealed.json'}
        later_manifest = batch(later, [later_slot])
        additional = {later_slot: dict(entry=later_manifest['entries'][1], manifest=later_manifest,
                                       cipher_path='verified/later.sealed.json')}
        events = []
        readers = []
        def forecast_replay(entry, raw, manifest, source, rid, *args, history_sources, history_controls, history_replay_cache,
                            back_trial, back_pairs, back_holds, feature_rows, personal_add,
                            personal_pairs, personal_holds, read_forecast_evidence):
            events.append(('forecast', rid, source.head))
            readers.append(read_forecast_evidence)
            self.assertEqual(raw, b'first' if rid == legacy_rid else b'later')
            self.assertEqual(history_sources, {})
            personal_add(race_id=rid)
            feature_rows[rid] = (rid, None)
            if rid == later_rid:
                history_controls[rid] = forecast(rid)
                back_pairs[rid] = {name: forecast(rid) for name in settle.BACK_ARMS}
                personal_pairs[rid] = dict(forecast(rid), used_finishes=2)
            return forecast(rid)
        def result_replay(source, rid, key, original_meta, now):
            events.append(('result', rid, source.head))
            self.assertEqual(original_meta, current.index['originals'].get(rid) if rid in RACES[:2] else None)
            return dict(race_id=rid, day=DAY, result_status='VERIFIED_NORMAL', top3=[1,2,3])

        def prefetch(repo, head, paths, prefixes):
            folder = f'{settle.records.ROOT}/{DAY}'
            self.assertEqual((repo, head), (current.repo, current.head))
            if prefixes == (folder,):
                self.assertEqual(paths, {f"{folder}/{'b'*64}.sealed.json", f"{folder}/{'c'*64}.sealed.json"})
                events.append(('prefetch-results', current.head))
            else:
                self.assertEqual(prefixes, (folder, f'{settle.archive.ROOT}/{DAY}'))
                expected = {f"{folder}/{meta['evidence_sha256']}.sealed.json"
                            for meta in current.index['originals'].values()}
                for rid in RACES:
                    expected.update(settle.archive._refs(rid))
                    expected.update(settle.archive._form_refs(rid))
                self.assertEqual(paths, expected)
                events.append(('prefetch-inputs', current.head))
            raise settle.archive.GitCipherArchiveError('PREFETCH_FIXTURE_FAILURE')
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'first.sealed.json').write_bytes(b'first')
            legacy = (dict(manifest=old_manifest, directory=directory),
                      dict(eligible_slots=[legacy_slot], held_slots={hold_slot: 'SERVER_READBACK_AFTER_T15'}))
            with (
                patch.object(settle.batch_retention, 'read_retained_forecasts', return_value=additional),
                patch.object(settle.records, 'replay_registry', side_effect=lambda payload: payload),
                patch.object(settle.records, 'RecordStore', side_effect=lambda _, __, *, index_commit, reuse_owner_key:
                             {old.head: old, later.head: later}[index_commit]),
                patch.object(settle.archive, 'read_blob_bytes', return_value=b'later'),
                patch.object(settle.archive, 'prefetch_pinned_blobs', side_effect=prefetch),
                patch.object(settle, '_forecast_from_original', side_effect=forecast_replay),
                patch.object(settle, '_result_row', side_effect=result_replay),
            ):
                seen = []
                adds = []
                def failed_profile_add(**fields):
                    adds.append(fields['race_id'])
                    raise RuntimeError('private fixture replay error')

                personal = SimpleNamespace(add=failed_profile_add, report=lambda *_: self.fail('failed profile scored'))
                audit = SimpleNamespace(add=lambda row, _: seen.append(row),
                                        report=lambda: {'audited_races': len(seen)})
                report = settle._score_archived_day(None, current, b'', None, None, None,
                    lambda: settle.clock('2026-11-29T00:00:00Z'), legacy,
                    feature_audit=audit, personal_study=personal,
                    progress=lambda stage: events.append(('stage', stage)))
                self.assertEqual(adds, [legacy_rid])
                additional[legacy_slot] = additional[later_slot]
                with self.assertRaisesRegex(ValueError, 'DUPLICATE_FIRST_SLOT'):
                    settle._score_archived_day(None, current, b'', None, None, None, lambda: None, legacy)
        self.assertEqual(len(readers), 2)
        self.assertIs(readers[0], readers[1])
        self.assertTrue(callable(readers[0]))
        self.assertEqual(events, [
            ('stage', 'OFFICIAL_INPUT_PREFETCH_STARTED'), ('prefetch-inputs', current.head),
            ('stage', 'OFFICIAL_INPUT_PREFETCH_BOUNDED_LAZY_READ_FALLBACK'),
            ('forecast', legacy_rid, old.head), ('forecast', later_rid, later.head), ('stage', 'DT_REPLAY_FINISHED'),
            ('prefetch-results', current.head), *(('result', rid, current.head) for rid in [*RACES, added_rid]),
            ('stage', 'RESULT_REPLAY_FINISHED'),
        ])
        self.assertEqual(set(seen), {legacy_rid, later_rid})
        self.assertEqual(report['feature_audit'], {'audited_races': 2, 'unaudited_replayed_races': 0})
        self.assertEqual(report['registered_races'], 4)
        self.assertEqual(report['owner_originals_replayed'], 2)
        self.assertEqual(report['metrics']['predicted_evaluable'], 2)
        self.assertEqual(report['metrics']['paired_back']['official_scorable_pairs'], 1)
        self.assertEqual(report['metrics']['paired_personal_history']['official_scorable_pairs'], 1)
        self.assertEqual(report['metrics']['paired_personal_history']['official_prior_personal_finish_exposures'], 2)
        personal = report['metrics']['paired_personal_history']['paired_one_point']
        self.assertEqual((personal['baseline'], personal['comparison']),
                         ('archive_seven', 'seven_and_personal_days_8_to_30'))
        self.assertEqual(personal['exacta']['paired_races'], 1)
        self.assertEqual(report['metrics']['personal_history_study'],
                         dict(state='HOLD_PROFILE_STUDY_SCORING_UNVERIFIED', prospectively_sealed=False))
        paired = report['metrics']['paired_history']
        self.assertEqual((paired['registered_day'], paired['retained_pairs']), (4, 1))
        self.assertEqual(paired['official_history']['predicted_evaluable'], 1)
        self.assertEqual(paired['no_history']['predicted_evaluable'], 1)
        self.assertEqual(paired['paired_one_point']['baseline'], 'no_history')
        self.assertEqual(paired['paired_one_point']['comparison'], 'official_history')
        self.assertEqual(paired['paired_one_point']['trifecta']['paired_races'], 1)
        self.assertNotIn('proper_scores', paired['no_history'])
        self.assertTrue(report['day_inventory_complete'])
        self.assertEqual(report['missing_venues'], 0)
        self.assertEqual(report['timed_originals'], {'legacy': 1, 'additional': 1})
        self.assertEqual(report['forecast_holds'], {'SERVER_READBACK_AFTER_T15': 1, 'SAVED_ORIGINAL_MISSING': 1})


if __name__ == '__main__':
    unittest.main()
