from datetime import datetime, timezone
from hashlib import sha256
from itertools import permutations
import json
import unittest
from unittest.mock import Mock, patch

from race_ai.gorical import line_contest_study as contest_study, line_hold_outcomes as outcomes
from race_ai.gorical import line_hold_replay as replay
from race_ai.gorical.model import MODEL_VERSION, SimulationConfig
from race_ai.gorical.replay import seed_for
from research.chatgpt_dt_r1.policy import clock, digest
from research.chatgpt_dt_r1.test_line_hold_public_score import DAY as PROSPECTIVE_DAY, fixtures, roster_for
from scripts import keirin_gorical_line_hold_prospective_outcomes as prospective_cli


CONTEST_CHECKER = 'race_ai.gorical.line_contest_study.checked_prospective_contest'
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
        config=SimulationConfig().forecast_config(),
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

    def test_paired_forecasts_use_one_retained_result_and_require_the_same_cohort(self):
        _, private = evidence()
        case = private['cases'][0]
        control = case['forecast']
        trifecta = dict(control['trifecta'])
        trifecta['1-2-3'] += trifecta['7-6-5']
        trifecta['7-6-5'] = 0
        challenger = dict(control, trifecta=trifecta)
        cases = [outcomes._validated_case(case, DAY, SOURCE_RUN, AT)]
        result = RESULT, {'results': ('8' * 64, {}), 'rosters': ('9' * 64, {})}
        with (patch.object(outcomes.archive, '_cmd', return_value=(0, '')),
              patch.object(outcomes, '_published_results_at', return_value=result) as read_results,
              patch.object(outcomes.public_scores, '_index_results', return_value=({}, AT)),
              patch.object(outcomes.public_scores, '_index_roster',
                           return_value={RACE: {'published_cutoff_at': CUTOFF}}),
              patch.object(outcomes.public_scores, '_result', return_value=('matched', (1, 2, 3))) as select_result):
            with self.assertRaisesRegex(ValueError, 'PAIRED_FORECAST_SUPPORT'):
                outcomes._score_cases('.', DAY, RESULT, cases, AT, outcomes.EXACT_MATCH, paired_forecasts={})
            read_results.assert_not_called()
            report, rows, _ = outcomes._score_cases('.', DAY, RESULT, cases, AT, outcomes.EXACT_MATCH,
                                                      paired_forecasts={RACE: challenger})
        read_results.assert_called_once_with('.', DAY, RESULT)
        select_result.assert_called_once()
        self.assertEqual(report['scored_races'], 1)
        self.assertLess(rows[0]['challenger_scores']['trifecta']['log_loss'], rows[0]['scores']['trifecta']['log_loss'])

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


class ProspectiveLineHoldOutcomesTests(unittest.TestCase):
    at = clock(f'{PROSPECTIVE_DAY}T14:00:00+09:00')
    cutoff = f'{PROSPECTIVE_DAY}T13:00:00+09:00'
    inputs = f'{PROSPECTIVE_DAY}T12:00:00+09:00'
    sealed = f'{PROSPECTIVE_DAY}T12:10:00+09:00'

    def cohort(self, *, race_count=2, verified_count=1):
        from scripts import keirin_gorical_line_hold_shadow as native

        _, selections, published = fixtures(race_count, cars=tuple(range(1, 8)))
        cases = []
        for race_id in selections:
            case = evidence()[1]['cases'][0]
            case.update(race_id=race_id, cutoff_at=clock(self.cutoff).isoformat(), inputs_as_of=self.inputs)
            case['forecast'].update(race_id=race_id, cutoff_at=case['cutoff_at'], inputs_as_of=self.inputs,
                                    seed=seed_for(race_id))
            case['source_proof']['readback_at'] = f'{PROSPECTIVE_DAY}T09:00:00+09:00'
            cases.append(case)
        rows = native._rows(cases, PROSPECTIVE_DAY)
        verified = native._rows(cases[:verified_count], PROSPECTIVE_DAY)
        report = dict(schema=replay.PREPARED_SCHEMA, scope=replay.PROSPECTIVE_SCOPE, day_jst=PROSPECTIVE_DAY,
                      source_run_id=SOURCE_RUN, producer_run_id=RUN, index_commit='d' * 40, code_commit=HEAD,
                      model_version=MODEL_VERSION, slots=rows, prepared_races=race_count,
                      strict_history_races=3 * race_count, history_backed_forecasts=race_count)
        proof = dict(schema=native.ORIGIN_SCHEMA, day_jst=PROSPECTIVE_DAY, run_id=RUN, code_commit=HEAD,
                     index_commit=report['index_commit'], source_run_id=SOURCE_RUN, prepared_races=race_count,
                     strict_history_races=3 * race_count, history_backed_forecasts=race_count,
                     verified_pre_cutoff_forecasts=verified_count,
                     readback_completed_at=clock(f'{PROSPECTIVE_DAY}T12:20:00+09:00').isoformat(),
                     verified_slot_set_sha256=digest(verified), producer_evidence_sha256=digest(report),
                     metrics_cipher_sha256=sha256(SEALED).hexdigest())
        retained = dict(run_id=RUN, day_jst=PROSPECTIVE_DAY, archive_commit=INDEX, evidence_sha256='0' * 64,
                        proof=proof, verified_slots=verified, forecast_cipher=SEALED)
        return retained, dict(report=report, cases=cases), published, roster_for(selections)

    def invoke(self, retained, private, published, roster, *, now=None, cutoff_policy=outcomes.AFTER_BOTH_CUTOFFS,
               missing_archive=False, code_known=True):
        self.opened = Mock(return_value=private)
        self.result_reader = Mock(return_value=(RESULT, {'results': ('8' * 64, published), 'rosters': ('9' * 64, roster)}))
        from race_ai.gorical import line_hold_archive

        with (patch.object(line_hold_archive, 'read_prospective_origin',
                           return_value=retained if not missing_archive else None) as restore,
              patch.object(outcomes.archive, '_cmd', side_effect=[(0 if code_known else 1, ''), (0, '')]),
              patch.object(outcomes.codec, '_checked_cipher', return_value={'observed_at': self.sealed}),
              patch.object(outcomes, 'check_score_metrics') as checked,
              patch.object(outcomes, 'open_score_metrics', self.opened),
              patch.object(outcomes, '_published_results_at', self.result_reader)):
            result = outcomes.evaluate_prospective('.', PROSPECTIVE_DAY, archive_commit=INDEX, origin_run_id=RUN,
                                                   result_commit=RESULT, private_pem=b'fixture',
                                                   cutoff_policy=cutoff_policy, now=now or self.at)
        restore.assert_called_once_with('.', INDEX, RUN)
        checked.assert_called_once_with(SEALED, PROSPECTIVE_DAY,
                                        report_ref=retained['proof']['producer_evidence_sha256'],
                                        scope=outcomes.OFFICIAL_LINE_HOLD_FORECAST_SCOPE)
        return result

    def test_scores_only_verified_slots_after_both_declared_cutoffs(self):
        retained, private, published, roster = self.cohort()
        roster['races'][0]['published_cutoff_at'] = f'{PROSPECTIVE_DAY}T13:02:00+09:00'
        public, details = self.invoke(retained, private, published, roster)
        self.assertEqual(public['schema'], 'GORICAL_OFFICIAL_LINE_HOLD_PROSPECTIVE_OUTCOMES_V1')
        self.assertEqual(public['scope'], 'PROSPECTIVE_PUBLIC_TWO_PROVIDER_LINE_HOLD_OUTCOMES')
        self.assertEqual(public.keys(), prospective_cli._PUBLIC_FIELDS)
        self.assertEqual((public['prepared_forecasts'], public['cohort_forecasts'],
                          public['unverified_forecasts_held'], public['prospective_forecasts']), (2, 1, 1, 1))
        self.assertEqual((public['distinct_cutoff_scored'], public['scored_races']), (1, 1))
        self.assertEqual(public['origin_proof_sha256'], digest(retained['proof']))
        self.assertEqual(public['forecast_cipher_sha256'], sha256(SEALED).hexdigest())
        self.assertEqual((public['result_sha256'], public['roster_sha256']), ('8' * 64, '9' * 64))
        self.assertEqual([row['race_id'] for row in details['cases']], [private['cases'][0]['race_id']])
        self.assertEqual(details['scores']['trifecta']['races'], 1)
        self.assertNotIn('contest_comparison', details)
        self.assertNotIn(private['cases'][0]['race_id'], json.dumps(public))
        self.assertNotIn('log_loss', json.dumps(public))
        strict, _ = self.invoke(retained, private, published, roster, cutoff_policy=outcomes.EXACT_MATCH)
        self.assertEqual(strict['result_states']['roster_unverified'], 1)
        comparison = published['races'][0]['comparison']
        comparison['sources'][0]['checked_at'] = roster['races'][0]['published_cutoff_at']
        early, _ = self.invoke(retained, private, published, roster)
        self.assertEqual(early['result_states']['malformed'], 1)
        self.assertEqual(early['scored_races'], 0)

    def contest_case(self, case, study=contest_study.STUDY_SHA256):
        control = case['forecast']
        trifecta = dict(control['trifecta'])
        trifecta['3-2-1'] += trifecta['7-6-5']
        trifecta['7-6-5'] = 0
        forecast = dict(control, trifecta=trifecta)
        case.update(line_status='CONTESTED', contest_study_sha256=study, contest_layout_sha256='b' * 64,
                    contest_forecast=forecast, contest_forecast_sha256=digest(forecast))
        return forecast

    def test_verified_contest_subset_shares_a_result_read_without_changing_baseline(self):
        retained, private, published, roster = self.cohort(race_count=3, verified_count=2)
        candidate, baseline, unverified = private['cases']
        self.contest_case(candidate)
        self.contest_case(unverified)
        retained['proof']['contest_study_sha256'] = contest_study.STUDY_SHA256
        checker = Mock(side_effect=lambda case, day: case.get('contest_forecast'))
        with patch(CONTEST_CHECKER, checker):
            report, details = self.invoke(retained, private, published, roster)
        self.result_reader.assert_called_once_with('.', PROSPECTIVE_DAY, RESULT)
        self.assertEqual(report.keys(), prospective_cli._PUBLIC_FIELDS)
        self.assertEqual((report['cohort_forecasts'], report['scored_races']), (2, 2))
        self.assertEqual(details['scores']['trifecta']['races'], 2)
        self.assertEqual([row['race_id'] for row in details['cases']], [candidate['race_id'], baseline['race_id']])
        self.assertTrue(all('challenger_scores' not in row for row in details['cases']))
        self.assertNotIn('contest_comparison', report)
        self.assertTrue(all(call.args[0] is not unverified for call in checker.call_args_list))
        contest = details['contest_comparison']
        self.assertEqual((contest['cohort_forecasts'], contest['scored_races']), (1, 1))
        self.assertEqual(contest['contest_study_sha256'], candidate['contest_study_sha256'])
        self.assertEqual(contest['model_version'], candidate['forecast']['model_version'])
        self.assertEqual(contest['configuration_sha256'], digest(candidate['forecast']['config']))
        self.assertEqual([row['race_id'] for row in contest['cases']], [candidate['race_id']])
        scored = contest['cases'][0]
        self.assertLess(scored['challenger_scores']['trifecta']['log_loss'], scored['scores']['trifecta']['log_loss'])
        self.assertEqual(contest['baseline']['trifecta']['races'], 1)
        self.assertEqual(contest['challenger']['trifecta']['races'], 1)

    def test_verified_contest_remains_unscored_without_a_result_or_both_cutoff_margins(self):
        for expected_state in ('missing', 'held'):
            with self.subTest(state=expected_state):
                retained, private, published, roster = self.cohort()
                self.contest_case(private['cases'][0])
                retained['proof']['contest_study_sha256'] = contest_study.STUDY_SHA256
                if expected_state == 'missing':
                    published['races'].pop(0)
                else:
                    roster['races'][0]['published_cutoff_at'] = f'{PROSPECTIVE_DAY}T12:34:00+09:00'
                with patch(CONTEST_CHECKER, side_effect=lambda case, day: case.get('contest_forecast')):
                    report, details = self.invoke(retained, private, published, roster)
                self.assertEqual(report['result_states'][expected_state], 1)
                self.assertEqual(report['scored_races'], 0)
                comparison = details['contest_comparison']
                self.assertEqual(comparison['scored_races'], 0)
                self.assertFalse(comparison['baseline'])
                self.assertFalse(comparison['challenger'])
                expected = dict(race_id=private['cases'][0]['race_id'], state=expected_state)
                if expected_state == 'held':
                    expected['exclusion'] = outcomes.PUBLIC_T15_HOLD
                self.assertEqual(comparison['cases'], [expected])

    def test_missing_or_unrecognized_study_proof_never_checks_candidate_bytes(self):
        for study in (None, 'c' * 64):
            with self.subTest(study=study):
                retained, private, published, roster = self.cohort()
                self.contest_case(private['cases'][0])
                private['cases'][0]['contest_forecast'] = None
                if study is not None:
                    retained['proof']['contest_study_sha256'] = study
                with patch(CONTEST_CHECKER) as checker:
                    report, details = self.invoke(retained, private, published, roster)
                checker.assert_not_called()
                self.result_reader.assert_called_once_with('.', PROSPECTIVE_DAY, RESULT)
                self.assertEqual(report['scored_races'], 1)
                self.assertEqual(details['scores']['trifecta']['races'], 1)
                self.assertNotIn('contest_comparison', details)

    def test_invalid_or_mixed_candidate_holds_the_whole_study_but_scores_baseline(self):
        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                retained, private, published, roster = self.cohort(verified_count=2)
                self.contest_case(private['cases'][0])
                self.contest_case(private['cases'][1], study='c' * 64)
                retained['proof']['contest_study_sha256'] = contest_study.STUDY_SHA256
                check = (Mock(side_effect=lambda case, day: case.get('contest_forecast')) if mixed
                         else Mock(side_effect=[private['cases'][0]['contest_forecast'],
                                               ValueError('GORICAL_LINE_CONTEST_INVALID_TEST')]))
                with patch(CONTEST_CHECKER, check):
                    report, details = self.invoke(retained, private, published, roster)
                self.assertEqual(check.call_count, 2)
                self.result_reader.assert_called_once_with('.', PROSPECTIVE_DAY, RESULT)
                self.assertEqual(report['scored_races'], 2)
                self.assertEqual(details['scores']['trifecta']['races'], 2)
                self.assertNotIn('contest_comparison', details)

    def test_pending_snapshot_can_be_reported_before_cutoffs(self):
        retained, private, published, roster = self.cohort()
        checked_at = f'{PROSPECTIVE_DAY}T12:30:00+09:00'
        pending = dict(published, checked_at=checked_at, races=[
            dict(race_id=row['race_id'], state='pending', reason='incomplete') for row in published['races']])
        public, details = self.invoke(retained, private, pending, roster, now=clock(checked_at))
        self.assertEqual(public['result_states']['pending'], 1)
        self.assertEqual(public['scored_races'], 0)
        self.assertFalse(details['scores'])

    def test_prospective_scoring_requires_readback_by_both_cutoff_margins(self):
        retained, private, published, roster = self.cohort()
        roster['races'][0]['published_cutoff_at'] = f'{PROSPECTIVE_DAY}T12:34:00+09:00'
        public, details = self.invoke(retained, private, published, roster)
        self.assertEqual(public['cohort_forecasts'], 1)
        self.assertEqual(public['result_states']['held'], 1)
        self.assertEqual(public['public_cutoff_margin_held'], 1)
        self.assertEqual(public['scored_races'], 0)
        self.assertFalse(details['scores'])
        roster['races'][0]['published_cutoff_at'] = f'{PROSPECTIVE_DAY}T12:35:00+09:00'
        boundary, _ = self.invoke(retained, private, published, roster)
        self.assertEqual(boundary['scored_races'], 1)
        self.assertEqual(boundary['public_cutoff_margin_held'], 0)

    def test_origin_cipher_scope_manifest_and_slots_are_checked_before_any_result_read(self):
        for reason in ('missing', 'code', 'cipher', 'report', 'clock', 'unknown slot', 'missing slot', 'forecast'):
            with self.subTest(reason=reason):
                retained, private, published, roster = self.cohort()
                proof = retained['proof']
                flags = {}
                if reason == 'missing':
                    flags['missing_archive'] = True
                elif reason == 'code':
                    flags['code_known'] = False
                elif reason == 'cipher':
                    retained['forecast_cipher'] = b'wrong encrypted body'
                elif reason == 'report':
                    private['report']['source_run_id'] = '4567'
                elif reason == 'clock':
                    proof['readback_completed_at'] = clock(self.cutoff).isoformat()
                elif reason == 'unknown slot':
                    retained['verified_slots'][0] = dict(retained['verified_slots'][0], slot_sha256='f' * 64)
                    proof['verified_slot_set_sha256'] = digest(retained['verified_slots'])
                elif reason == 'missing slot':
                    private['cases'].pop(0)
                else:
                    private['cases'][0]['forecast']['training_sha256'] = 'e' * 64
                with self.assertRaises(ValueError):
                    self.invoke(retained, private, published, roster, **flags)
                self.result_reader.assert_not_called()
