from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from race_ai import keirin_nationwide_auto_generator as baseline_model
from race_ai.gorical import freeze, settlement
from race_ai.gorical.model import SimulationConfig, predict
from race_ai.gorical.pace_trial import make_pace_trial
from research.chatgpt_dt_r1.policy import digest
from tests import test_gorical_freeze as fixture
from tests.test_gorical_model import card
from tests.test_gorical_pace_trial import REGISTERED


class GoricalSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.GoricalFreezeTests.setUpClass()

    def setUp(self):
        producer = fixture.GoricalFreezeTests()
        producer.setUp()
        self.addCleanup(producer.doCleanups)
        self.original = producer.store.index['originals'][fixture.RACE]
        self.original['baseline_cipher_sha256'] = 'd' * 64
        def source_without_timing(race_id, input_at):
            normal = producer.source(race_id, input_at)
            context = {key: value for key, value in normal.card['context'].items() if key != 'lap_m'}
            return freeze.OfficialInputs(dict(normal.card, context=context), normal.history)

        producer.freeze_day(source=source_without_timing)
        self.private = producer.private
        self.producer = producer
        self.public = producer.public
        path, = producer.folder.iterdir()
        self.raw = path.read_bytes()
        self.row = {
            'slot_sha256': path.name.removesuffix('.sealed.json'),
            'cipher_sha256': sha256(self.raw).hexdigest(),
            'archive_commit': fixture.COMMIT,
            'cutoff_at': fixture.CUTOFF.isoformat(),
        }
        body = dict(self.row, schema='GORICAL_PRE_CUTOFF_ORIGIN_V1', run_id='12345',
                    code_sha=fixture.CODE, archive_revision='c' * 40,
                    latest_server_evidence_at=(fixture.START + timedelta(minutes=4)).isoformat(),
                    job_ids=[11, 12], artifact_ids=[21, 22], artifact_zip_digests=['3' * 64, '4' * 64])
        self.proof = dict(body, evidence_sha256=digest(body))
        at = (fixture.CUTOFF + timedelta(minutes=7)).isoformat()
        self.result = {
            'race_id': fixture.RACE, 'day': fixture.DAY, 'venue_code': '01',
            'source_admission_status': 'ADMITTED', 'result_admission_status': 'ADMITTED',
            'pre_cutoff_authenticated': True, 'source_available_at_verified': True,
            'official_result_authenticated': True, 'cutoff_at': fixture.CUTOFF.isoformat(),
            'result_at': at, 'source_original_evidence_sha256': self.original['evidence_sha256'],
            'result_source_sha256': '9' * 64, 'result_revision_evidence_sha256': '2' * 64,
            'riders': [{'car': item['number'], 'official_registration_id': item['rider_id'],
                        'competition_points': None} for item in card()['entrants']],
            'result_rows': [{'car': number, 'rank': number, 'status': 'FINISHED'}
                            for number in range(1, 8)],
            'official_back_leader_car': None,
        }

    def score(self, records=None, result=None, revisions=None, original=None, baseline_lookup=None,
              error_hypotheses=None, preservation_evidence=None, publication_binding=None, **options):
        if records is None:
            records = [(self.row, self.raw, self.proof)]
        if result is None:
            result = self.result
        if original is None:
            original = self.original
        if revisions is None:
            revisions = [self.result['result_revision_evidence_sha256']]
        return settlement.score_verified(fixture.DAY, records, lambda race_id: (original, result, revisions),
                                         private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10),
                                         official_baseline_lookup=baseline_lookup,
                                         error_hypotheses=error_hypotheses, preservation_evidence=preservation_evidence,
                                         publication_binding=publication_binding, **options)

    def matching_baseline(self):
        captured = (fixture.START - timedelta(minutes=2)).isoformat()
        generated = (fixture.START - timedelta(minutes=1)).isoformat()
        snapshot = dict(race_id=fixture.RACE, published_cutoff_at=fixture.CUTOFF.isoformat(),
                        as_of=captured, riders=[{'car': car} for car in range(1, 8)])
        baseline = dict(
            schema=baseline_model.PREDICTION, race_id=fixture.RACE,
            published_cutoff_at=fixture.CUTOFF.isoformat(),
            source_as_of=captured, generated_at=generated, source_facts_sha256=baseline_model.digest(snapshot),
            A={'model': baseline_model.MODEL_A, 'ranked_tickets': [[1, 2, 3], [3, 1, 2], [2, 1, 3], [3, 2, 1]]},
            B={'model': baseline_model.MODEL_B, 'ranked_tickets': [[2, 1, 3], [1, 2, 3]]},
        )
        baseline['prediction_sha256'] = baseline_model.digest(baseline)
        return dict(day_jst=fixture.DAY, race_id=fixture.RACE, snapshot=snapshot, baseline=baseline,
                    baseline_cipher_sha256=self.original['baseline_cipher_sha256'], baseline_sealed_at=generated)

    def test_shared_source_ticket_pairs_use_equal_top_k_and_never_claim_probability_metrics(self):
        result = dict(self.result, source_verified_at=fixture.START.isoformat(),
                      source_attestation_sha256='c' * 64)
        report = self.score(result=result, baseline_lookup=lambda original: self.matching_baseline())
        benchmark = report['paired_official_ab_tickets']
        self.assertFalse(benchmark['same_information_clock_verified'])
        self.assertEqual(report['comparison']['eligible_matches'], 0)
        payload = freeze.codec.decrypt_evidence(self.raw, self.private)
        selection = payload['ticket_selection']
        stats = report['pre_cutoff_ticket_selection'][selection['policy']][payload['forecast']['model_version']]
        self.assertEqual(stats['hit1'], int(selection['tickets'][0] == '1-2-3'))
        self.assertEqual(stats['hit_selected'], int('1-2-3' in selection['tickets']))
        self.assertEqual(stats['mean_tickets'], len(selection['tickets']))
        from race_ai.gorical.shadow_archive import public_score_report

        public = public_score_report(fixture.DAY, report, {'input_binding_sha256': 'a' * 64})
        self.assertNotIn('pre_cutoff_ticket_selection', public)
        self.assertEqual(benchmark['metrics']['A']['top1']['official_hits'], 1)
        self.assertEqual(benchmark['metrics']['A']['top4']['paired_races'], 1)
        self.assertEqual(benchmark['metrics']['B']['top1']['official_hits'], 0)
        self.assertNotIn('top4', benchmark['metrics']['B'])
        self.assertEqual(benchmark['coverage']['B_top4_insufficient_ranked_tickets'], 1)
        self.assertNotIn('log_loss', str(benchmark))
        self.assertNotIn('brier', str(benchmark))

    def test_ticket_benchmark_holds_late_source_and_substituted_cutoff(self):
        baseline = self.matching_baseline()
        result = dict(self.result, source_verified_at=(fixture.START + timedelta(minutes=6)).isoformat(),
                      source_attestation_sha256='c' * 64)
        report = self.score(result=result, baseline_lookup=lambda _: baseline)
        self.assertEqual(report['paired_official_ab_tickets']['coverage']['official_comparator_timing_held'], 1)
        self.assertEqual(report['counts']['scored'], 1)
        result['source_verified_at'] = fixture.START.isoformat()
        baseline['baseline']['published_cutoff_at'] = (fixture.CUTOFF + timedelta(minutes=1)).isoformat()
        report = self.score(result=result, baseline_lookup=lambda _: baseline)
        self.assertEqual(report['paired_official_ab_tickets']['coverage']['official_comparator_source_mismatch'], 1)
        self.assertFalse(report['paired_official_ab_tickets']['metrics'])

    def test_scores_only_the_encrypted_verified_pre_cutoff_original(self):
        report = self.score()
        self.assertEqual(report['counts']['verified_originals'], 1)
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['scores']['trifecta']['races'], 1)
        self.assertNotIn('back_leader', report['scores'])
        self.assertEqual(report['comparison']['eligible_matches'], 0)
        for private in ('race_id', fixture.RACE, '1-2-3', 'riders', 'predictions'):
            self.assertNotIn(private, str(report))
        self.assertEqual(report['settlement_sha256'], self.score()['settlement_sha256'])

    def test_bound_chiba_borrowed_meeting_finish_still_settles(self):
        day, race = '2020-12-13', '202012133212'
        cutoff = fixture.CUTOFF.replace(year=2020, month=12, day=13)
        original = dict(self.original, race_id=race, cutoff_at=cutoff.isoformat())
        payload = dict(race_id=race, day_jst=day, cutoff_at=cutoff.isoformat(),
                       source_record_sha256=digest(original))
        result = dict(self.result, race_id=race, day=day, venue_code='32', cutoff_at=cutoff.isoformat(),
                      result_at=(cutoff + timedelta(minutes=7)).isoformat())
        revision = result['result_revision_evidence_sha256']
        state, revisions, selected, values = settlement._official_finish(
            payload, lambda _: (original, result, [revision]), cutoff + timedelta(minutes=10))
        self.assertEqual(state, 'scored')
        self.assertEqual((revisions, selected), ([revision], revision))
        self.assertEqual(values[0]['finish'], list(range(1, 8)))

    def test_daily_publication_binding_tracks_exact_revision_without_using_numeric_scores(self):
        first, later, changed_calculation = {}, {}, {}
        current = self.score(publication_binding=first)
        corrected = self.score(
            result=dict(self.result, result_revision_evidence_sha256='a' * 64),
            revisions=['a' * 64], publication_binding=later)
        self.assertEqual(current['counts'], corrected['counts'])
        self.assertNotEqual(first, later)
        with patch.object(settlement, '_summarize', return_value={'fixture_numeric_metric': 1.25}):
            recalculated = self.score(publication_binding=changed_calculation)
        self.assertNotEqual(current['evaluation_sha256'], recalculated['evaluation_sha256'])
        self.assertEqual(first, changed_calculation)
        self.assertEqual(current, self.score())

    def test_v2_proof_uses_only_scored_slots_and_exact_selected_revision(self):
        original = self.score()
        entry = (self.row, self.raw, self.proof)
        selected = self.result['result_revision_evidence_sha256']
        expected = digest(dict(slot_sha256=self.row['slot_sha256'],
                               origin_evidence_sha256=self.proof['evidence_sha256'],
                               official_result_revision_sha256=selected))
        bindings = {'v2_settlement_proofs': {}}
        self.assertEqual(self.score(publication_binding=bindings), original)
        self.assertEqual(bindings['v2_settlement_proofs'], {selected: expected})

        corrected = dict(self.result, result_revision_evidence_sha256='a' * 64)
        updated = {'v2_settlement_proofs': {}}
        self.score(result=corrected, revisions=[selected, 'a' * 64], publication_binding=updated)
        self.assertEqual(set(updated['v2_settlement_proofs']), {'a' * 64})
        self.assertNotIn(expected, updated['v2_settlement_proofs'].values())

        row, raw, proof = self.legacy_record()
        for records, revisions in (([entry], []), ([(row, raw, proof)], [selected]),
                                   ([entry, (row, raw, proof)], [selected])):
            sink = {'v2_settlement_proofs': {}}
            self.score(records=records, revisions=revisions, publication_binding=sink)
            self.assertFalse(sink['v2_settlement_proofs'])

    def legacy_record(self):
        legacy = freeze.codec.decrypt_evidence(self.raw, self.private)
        legacy['schema'] = freeze.LEGACY_SCHEMA
        legacy.pop('ticket_selection')
        raw = freeze.codec.seal_evidence(legacy, self.public, fixture.DAY, legacy['seal_started_at'])
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest())
        proof = dict(self.proof, cipher_sha256=row['cipher_sha256'])
        proof['evidence_sha256'] = digest({k: v for k, v in proof.items() if k != 'evidence_sha256'})
        return row, raw, proof

    def test_owner_result_proof_admits_a_legacy_original_only_for_its_verified_latest_result(self):
        legacy = self.legacy_record()
        row, _, proof = legacy
        selected = self.result['result_revision_evidence_sha256']
        expected = digest(dict(slot_sha256=row['slot_sha256'], origin_evidence_sha256=proof['evidence_sha256'],
                               official_result_revision_sha256=selected))
        binding = {'owner_display_result_revision': selected, 'v2_settlement_proofs': {}}
        self.assertEqual(self.score(records=[legacy], publication_binding=binding), self.score(records=[legacy]))
        self.assertEqual(binding['owner_display_result_proof_sha256'], expected)
        self.assertEqual(binding['v2_settlement_proofs'], {})

        corrected = dict(self.result, result_revision_evidence_sha256='a' * 64)
        conflict = (self.row, self.raw, self.proof)
        for arguments in (dict(revisions=[]), dict(result=corrected, revisions=[selected, 'a' * 64]),
                          dict(records=[legacy, conflict])):
            attempted = {'owner_display_result_revision': selected}
            self.score(**({'records': [legacy]} | arguments), publication_binding=attempted)
            self.assertNotIn('owner_display_result_proof_sha256', attempted)

    def test_owner_held_result_is_bound_without_granting_an_accuracy_proof(self):
        selected = self.result['result_revision_evidence_sha256']
        result = dict(self.result, result_rows=self.result['result_rows'][:-1] +
                      [dict(car=7, rank=None, status='DISQUALIFIED')])
        expected = digest(dict(slot_sha256=self.row['slot_sha256'],
                               origin_evidence_sha256=self.proof['evidence_sha256'],
                               official_result_revision_sha256=selected, result_status='HELD'))
        binding = dict(owner_display_result_revision=selected, v2_settlement_proofs={})
        report = self.score(result=result, publication_binding=binding)
        self.assertEqual(report, self.score(result=result))
        self.assertEqual(report['counts']['scored'], 0)
        self.assertEqual(report['coverage'], {'normal_official_result_unavailable': 1})
        self.assertEqual(binding['owner_display_held_result_proof_sha256'], expected)
        self.assertNotIn('owner_display_result_proof_sha256', binding)
        self.assertEqual(binding['v2_settlement_proofs'], {})

        legacy = self.legacy_record()
        for overrides in (
                dict(result=dict(result, official_result_authenticated=False)),
                dict(result=dict(result, result_at=(fixture.CUTOFF + timedelta(minutes=10)).isoformat())),
                dict(result=dict(result, source_original_evidence_sha256='f' * 64)),
                dict(result=dict(result, result_revision_evidence_sha256='a' * 64), revisions=[selected, 'a' * 64]),
                dict(revisions=[selected, selected]),
                dict(records=[(self.row, self.raw, self.proof), legacy]),
                dict(exceptional_pending={fixture.RACE})):
            with self.subTest(overrides=tuple(overrides)):
                self.score(**(dict(result=result, publication_binding=binding) | overrides))
                self.assertNotIn('owner_display_held_result_proof_sha256', binding)
                self.assertNotIn('owner_display_result_proof_sha256', binding)
                self.assertEqual(binding['v2_settlement_proofs'], {})

    def test_error_hypotheses_are_bound_to_the_same_score_and_exclude_duplication_and_holds(self):
        record = (self.row, self.raw, self.proof)
        result = dict(self.result, official_back_leader_car=3)
        diagnostics = {}
        with_diagnostics = self.score(records=[record, record], result=result, error_hypotheses=diagnostics)
        self.assertEqual(with_diagnostics, self.score(records=[record, record], result=result))
        self.assertEqual(diagnostics['schema'], 'GORICAL_OFFICIAL_ERROR_HYPOTHESES_V1')
        self.assertEqual(diagnostics['scoring_evaluation_sha256'], with_diagnostics['evaluation_sha256'])
        self.assertEqual(diagnostics['scored_trifectas'], 1)
        self.assertEqual(set(diagnostics['categories']), {
            'ability', 'day_condition', 'tactics', 'line', 'physics', 'observation_error',
        })
        self.assertNotIn(fixture.RACE, str(diagnostics))

        held, missing = {}, dict(result, result_admission_status='HELD')
        self.assertEqual(self.score(result=missing, error_hypotheses=held), self.score(result=missing))
        self.assertEqual(held['scored_trifectas'], 0)

    def test_exceptional_podium_reuses_verified_original_for_one_private_diagnostic(self):
        result = deepcopy(self.result)
        result['result_rows'][-1].update(status='DISQUALIFIED', rank=None)
        record = (self.row, self.raw, self.proof)
        diagnostics = {}
        scored = self.score(records=[record, record], result=result, error_hypotheses=diagnostics)
        self.assertEqual(scored, self.score(records=[record, record], result=result))
        self.assertEqual(scored['counts']['scored'], 0)
        self.assertEqual(scored['coverage']['normal_official_result_unavailable'], 1)
        self.assertEqual(scored['comparison']['eligible_matches'], 0)
        self.assertEqual(diagnostics['scored_trifectas'], 0)
        podium = diagnostics['exceptional_podium']
        self.assertEqual(podium['trifecta']['races'], 1)
        self.assertIn('log_loss', podium['trifecta'])
        self.assertEqual(digest({key: value for key, value in diagnostics.items() if key != 'evidence_sha256'}),
                         diagnostics['evidence_sha256'])
        self.assertNotIn(fixture.RACE, str(podium))

        lower_tie = deepcopy(self.result)
        lower_tie['result_rows'][-1]['rank'] = 6
        diagnostics = {}
        self.score(result=lower_tie, error_hypotheses=diagnostics)
        self.assertEqual(podium, diagnostics['exceptional_podium'])

        diagnostics = {}
        conflict = deepcopy(self.proof)
        conflict['run_id'] = '12346'
        conflict['evidence_sha256'] = digest({key: value for key, value in conflict.items()
                                              if key != 'evidence_sha256'})
        conflicting = self.score(records=[record, (self.row, self.raw, conflict)], result=result,
                                 error_hypotheses=diagnostics)
        self.assertEqual(conflicting['coverage']['conflicting_verified_slot'], 1)
        self.assertNotIn('exceptional_podium', diagnostics)

    def test_exceptional_podium_holds_disputed_incomplete_and_unavailable_results(self):
        disqualification = deepcopy(self.result)
        disqualification['result_rows'][-1].update(status='DISQUALIFIED', rank=None)
        for name, change in {
            'third place tie': {'result_rows': [
                dict(row, rank=3) if row['car'] == 4 else row for row in disqualification['result_rows']]},
            'ranked disqualification': {'result_rows': [
                dict(row, rank=7) if row['car'] == 7 else row for row in disqualification['result_rows']]},
            'changed result roster': {'result_rows': disqualification['result_rows'][:-1]},
            'unverified result': {'official_result_authenticated': False},
            'wrong original': {'source_original_evidence_sha256': '8' * 64},
            'late result': {'result_at': (fixture.CUTOFF + timedelta(minutes=10)).isoformat()},
        }.items():
            with self.subTest(name=name):
                diagnostics = {}
                self.score(result=dict(disqualification, **change), error_hypotheses=diagnostics)
                self.assertNotIn('exceptional_podium', diagnostics)
        diagnostics = {}
        self.score(result=disqualification, error_hypotheses=diagnostics, exceptional_pending={fixture.RACE})
        self.assertNotIn('exceptional_podium', diagnostics)

    def test_malformed_exceptional_forecast_cannot_abort_daily_score(self):
        result = deepcopy(self.result)
        result['result_rows'][-1].update(status='DISQUALIFIED', rank=None)
        record = (self.row, self.raw, self.proof)
        row, payload = settlement._verified_payload(*record, fixture.DAY, self.private)
        trifecta = payload['forecast']['trifecta']
        oversized = dict(trifecta)
        oversized[next(iter(oversized))] = 10 ** 1000
        expected = self.score(result=result)
        for malformed in (list(trifecta), oversized):
            forecast = dict(payload['forecast'], trifecta=malformed)
            diagnostics = {}
            with self.subTest(type=type(malformed)), patch.object(
                settlement, '_verified_payload', return_value=(row, dict(payload, forecast=forecast)),
            ):
                self.assertEqual(self.score(result=result, error_hypotheses=diagnostics), expected)
                self.assertNotIn('exceptional_podium', diagnostics)

    def test_preservation_uses_verified_p1_without_requiring_result_and_excludes_conflicts(self):
        record = (self.row, self.raw, self.proof)
        missing = dict(self.result, result_admission_status='HELD')
        proof = {}
        report = self.score(records=[record, record], result=missing, preservation_evidence=proof)
        self.assertEqual(report, self.score(records=[record, record], result=missing))
        self.assertEqual(report['counts']['scored'], 0)
        slot = self.row['slot_sha256']
        self.assertEqual(proof, {slot: (fixture.RACE, self.row['cutoff_at'], digest(self.original),
                                      self.proof['latest_server_evidence_at'])})

        second = {k: v for k, v in self.proof.items() if k != 'evidence_sha256'}
        second['latest_server_evidence_at'] = (fixture.START + timedelta(minutes=5)).isoformat()
        second['evidence_sha256'] = digest(second)
        records = [record, (self.row, self.raw, second)]
        conflict = {}
        self.assertEqual(self.score(records=records, preservation_evidence=conflict), self.score(records=records))
        self.assertEqual(conflict, {slot: None})

        forged = {}
        self.score(records=[(self.row, self.raw, dict(self.proof, evidence_sha256='0' * 64))],
                   preservation_evidence=forged)
        self.assertEqual(forged, {})

    def test_ticket_pairs_require_the_verified_origin_and_exact_forecast_field(self):
        result = dict(self.result, source_verified_at=fixture.START.isoformat(),
                      source_attestation_sha256='c' * 64)
        baseline = Mock(return_value=self.matching_baseline())
        for key in ('pre_cutoff_authenticated', 'source_available_at_verified'):
            for value in (False, None):
                with self.subTest(flag=key, value=value):
                    unverified = dict(result)
                    unverified[key] = value
                    if value is None:
                        del unverified[key]
                    report = self.score(result=unverified, baseline_lookup=baseline)
                    self.assertEqual(report['counts']['scored'], 1)
                    benchmark = report['paired_official_ab_tickets']
                    self.assertEqual(benchmark['coverage']['official_comparator_origin_held'], 1)
                    self.assertFalse(benchmark['metrics'])
        baseline.assert_not_called()
        row, payload = settlement._verified_payload(self.row, self.raw, self.proof, fixture.DAY, self.private)
        payload['forecast']['trifecta'] = {'9-8-7': 0.8, '1-2-3': 0.2}
        with patch.object(settlement, '_verified_payload', return_value=(row, payload)):
            report = self.score(result=result, baseline_lookup=baseline)
        self.assertEqual(report['counts']['scored'], 1)
        benchmark = report['paired_official_ab_tickets']
        self.assertEqual(benchmark['coverage']['gorical_comparator_forecast_field_mismatch'], 1)
        self.assertFalse(benchmark['metrics'])

    def test_revised_authoritative_result_changes_fingerprint_without_double_scoring(self):
        changed = dict(self.result, result_revision_evidence_sha256='5' * 64,
                       result_source_sha256='8' * 64, official_back_leader_car=3)
        changed['result_rows'] = deepcopy(changed['result_rows'])
        changed['result_rows'][0]['rank'], changed['result_rows'][1]['rank'] = 2, 1
        report = self.score(result=changed, revisions=['2' * 64, '5' * 64],
                            records=[(self.row, self.raw, self.proof), (self.row, self.raw, self.proof)])
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['counts']['revised_result_slots'], 1)
        self.assertEqual(report['counts']['duplicate_records_ignored'], 1)
        self.assertEqual(report['scores']['back_leader']['races'], 1)
        self.assertNotEqual(report['settlement_sha256'], self.score()['settlement_sha256'])

    def test_official_original_and_result_revision_pins_fail_closed(self):
        substituted = dict(self.original, evidence_sha256='f' * 64)
        altered_original = self.score(original=substituted)
        self.assertEqual(altered_original['counts']['scored'], 0)
        self.assertEqual(altered_original['coverage']['official_original_mismatch'], 1)
        self.assertFalse(altered_original['scores'])
        previous = self.score(revisions=['2' * 64, '5' * 64])
        self.assertEqual(previous['counts']['scored'], 0)
        self.assertEqual(previous['coverage']['official_revision_mismatch'], 1)

    def baseline_timing_record(self, *, malformed=False, matched=False, extreme_seconds=None, all_laps=False):
        payload = freeze.codec.decrypt_evidence(self.raw, self.private)
        payload['baseline_half_lap_times'] = {
            car: dict(p10_seconds=12.0, mean_seconds=13.0, p90_seconds=14.0)
            for car in payload['forecast']['marginals']
        }
        if all_laps:
            payload['baseline_final_lap_times'] = {
                car: dict(p10_seconds=22.0, mean_seconds=24.0, p90_seconds=26.0)
                for car in payload['forecast']['marginals']
            }
            payload['baseline_early_half_lap_times'] = {
                car: dict(p10_seconds=10.0, mean_seconds=11.0, p90_seconds=12.0)
                for car in payload['forecast']['marginals']
            }
        if malformed:
            payload['baseline_half_lap_times']['1']['p90_seconds'] = 0
        if extreme_seconds is not None:
            payload['baseline_half_lap_times']['1'] = dict(
                p10_seconds=extreme_seconds, mean_seconds=extreme_seconds, p90_seconds=extreme_seconds)
        if matched:
            payload['matched_inputs'] = freeze.make_matched_inputs(
                payload, fixture.matched_source_proof(), fixture.matched_arms(payload['forecast']),
                payload['source_read_at'])
        raw = freeze.codec.seal_evidence(payload, self.public, fixture.DAY, payload['seal_started_at'])
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest())
        proof = dict(self.proof, cipher_sha256=row['cipher_sha256'])
        proof['evidence_sha256'] = digest({key: value for key, value in proof.items() if key != 'evidence_sha256'})
        return row, raw, proof

    def ordered_calibration_record(self, *, receipt='MATCH', matched=False, malformed=False):
        from race_ai.gorical.evolution import make_ordered_mc_calibration_trial

        day, race = '2026-12-03', '202612030101'
        at = fixture.START.replace(month=12, day=3)
        cutoff = at + timedelta(minutes=20)
        original = dict(self.original, race_id=race, cutoff_at=cutoff.isoformat())
        source = dict(card(), race_id=race, cutoff_at=cutoff.isoformat(), inputs_as_of=at.isoformat())
        forecast = predict(source, [], seed=freeze.seed_for(race), config=SimulationConfig())
        payload = dict(freeze.codec.decrypt_evidence(self.raw, self.private), day_jst=day, race_id=race,
                       slot_sha256=freeze._slot(day, race), cutoff_at=cutoff.isoformat(), input_at=at.isoformat(),
                       source_read_at=at.isoformat(), seal_started_at=at.isoformat(),
                       source_record_sha256=digest(original), forecast=forecast, forecast_sha256=digest(forecast),
                       ticket_selection=freeze.make_selection(forecast), safe_report=freeze._safe_report(day))
        trial = make_ordered_mc_calibration_trial(payload)
        payload['ordered_mc_calibration_trial'] = dict(trial, trial_sha256='0' * 64) if malformed else trial
        if matched:
            payload['matched_inputs'] = freeze.make_matched_inputs(
                payload, fixture.matched_source_proof(), fixture.matched_arms(forecast), at.isoformat())
        raw = freeze.codec.seal_evidence(payload, self.public, day, at.isoformat())
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest(), slot_sha256=payload['slot_sha256'],
                   cutoff_at=payload['cutoff_at'])
        proof = dict(self.proof, **row, latest_server_evidence_at=(at + timedelta(minutes=4)).isoformat())
        if receipt is not None:
            proof['ordered_mc_calibration_sha256'] = trial['trial_sha256'] if receipt == 'MATCH' else receipt
        proof['evidence_sha256'] = digest({key: value for key, value in proof.items() if key != 'evidence_sha256'})
        result = dict(self.result, day=day, race_id=race, cutoff_at=cutoff.isoformat(),
                      result_at=(cutoff + timedelta(minutes=7)).isoformat(), official_back_leader_car=2)
        return day, cutoff + timedelta(minutes=10), original, result, (row, raw, proof)

    def test_ordered_calibration_scores_once_from_the_same_verified_daily_result(self):
        from race_ai.gorical import evolution, pace_calibration

        day, at, original, result, record = self.ordered_calibration_record()
        lookup = Mock(return_value=(original, result, ['2' * 64]))
        report = settlement.score_verified(day, [record, record], lookup, private_pem=self.private, at=at)
        lookup.assert_called_once_with(result['race_id'])
        self.assertEqual(report['counts']['duplicate_records_ignored'], 1)
        self.assertEqual(report['counts']['scored'], 1)
        paired = report['ordered_mc_calibration_prospective']
        self.assertEqual(paired['study'], evolution.ordered_mc_calibration_study())
        self.assertEqual(paired['coverage'], dict(encountered=1, admitted=1, pending=0, held=0, scored=1))
        self.assertEqual(paired['outcome_totals']['current']['back_leader'],
                         paired['outcome_totals']['candidate']['back_leader'])
        self.assertNotEqual(paired['outcome_totals']['current']['trifecta'],
                            paired['outcome_totals']['candidate']['trifecta'])
        for market, total in paired['outcome_totals']['current'].items():
            self.assertEqual(pace_calibration._summarize_outcomes([total]), report['scores'][market])
        self.assertNotIn(result['race_id'], repr(paired))
        self.assertNotIn('1-2-3', repr(paired))
        self.assertNotIn('ordered_mc_calibration_prospective', self.score())

    def test_ordered_calibration_holds_bad_or_missing_proof_and_waits_for_result(self):
        for receipt, has_result, invalid, reason in (
            (None, True, False, 'ordered_mc_independent_readback_held'),
            ('9' * 64, True, False, 'ordered_mc_independent_readback_held'),
            ('MATCH', True, True, 'ordered_mc_trial_held'),
            ('MATCH', False, False, None),
        ):
            with self.subTest(receipt=receipt, reason=reason):
                day, at, original, result, record = self.ordered_calibration_record(receipt=receipt, malformed=invalid)
                lookup = Mock(return_value=(original, result if has_result else None, ['2' * 64]))
                report = settlement.score_verified(day, [record], lookup, private_pem=self.private, at=at)
                self.assertEqual(report['counts']['scored'], int(has_result))
                paired = report['ordered_mc_calibration_prospective']
                self.assertEqual(paired['coverage']['scored'], 0)
                if reason:
                    self.assertEqual(paired['holds'], {reason: 1})
                    self.assertEqual(paired['coverage']['held'], 1)
                else:
                    self.assertEqual(paired['coverage']['pending'], 1)
                self.assertEqual(paired['outcome_totals'], dict(current={}, candidate={}))

    def test_ordered_mc_only_bypasses_other_reports_and_unregistered_slots(self):
        lookup = Mock(return_value=(self.original, self.result, ['2' * 64]))
        unpaired = settlement.score_verified(fixture.DAY, [(self.row, self.raw, self.proof)], lookup,
            private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10), ordered_mc_only=True)
        self.assertNotIn('ordered_mc_calibration_prospective', unpaired)
        lookup.assert_not_called()

        day, at, _, _, record = self.ordered_calibration_record(receipt=None)
        held = settlement.score_verified(day, [record], lookup, private_pem=self.private, at=at,
                                         ordered_mc_only=True)['ordered_mc_calibration_prospective']
        self.assertEqual(held['coverage'], dict(encountered=1, admitted=0, pending=0, held=1, scored=0))
        self.assertEqual(held['holds'], {'ordered_mc_independent_readback_held': 1})
        lookup.assert_not_called()

        day, at, original, result, record = self.ordered_calibration_record(matched=True)
        primary = Mock(return_value=(original, result, ['2' * 64]))
        unused = Mock(side_effect=AssertionError('unrelated reader invoked'))
        report = settlement.score_verified(day, [record], primary, private_pem=self.private, at=at,
            ordered_mc_only=True, official_baseline_lookup=unused, official_timing_lookup=unused,
            official_paired_lookup=unused, pace_registration_lookup=unused)
        self.assertEqual(report['ordered_mc_calibration_prospective']['coverage']['scored'], 1)
        self.assertNotIn('official_half_lap_verification', report)
        self.assertNotIn('pace_prospective', report)
        self.assertEqual(report['comparison']['eligible_matches'], 0)
        primary.assert_called_once_with(result['race_id'])
        unused.assert_not_called()
        for mode in (dict(pace_only=True), dict(matched_days={})):
            with self.assertRaisesRegex(ValueError, 'EXCLUSIVE'):
                settlement.score_verified(day, [record], primary, private_pem=self.private, at=at,
                                          ordered_mc_only=True, **mode)

    def test_ordered_calibration_is_not_checked_in_comparison_or_pace_only_mode(self):
        from race_ai.gorical import evolution

        day, at, original, result, record = self.ordered_calibration_record(matched=True)
        lookup = Mock(return_value=(original, result, ['2' * 64]))
        with patch.object(evolution, 'checked_ordered_mc_calibration_trial',
                          wraps=evolution.checked_ordered_mc_calibration_trial) as check:
            for options in (dict(matched_days={}), dict(pace_only=True)):
                report = settlement.score_verified(day, [record], lookup, private_pem=self.private, at=at, **options)
                self.assertNotIn('ordered_mc_calibration_prospective', report)
            check.assert_not_called()
        lookup.assert_called_once_with(result['race_id'])

    def test_daily_prefetch_warms_only_the_pinned_slots_and_earlier_revisions(self):
        race = fixture.RACE
        other_race = race[:-2] + ('02' if race.endswith('01') else '01')
        at = fixture.CUTOFF + timedelta(minutes=10)
        earlier = dict(observed_at=(at - timedelta(seconds=1)).isoformat(), evidence_sha256='2' * 64)
        equality = dict(observed_at=at.isoformat(), evidence_sha256='3' * 64)
        store = SimpleNamespace(day=fixture.DAY, head=fixture.COMMIT, index={
            'originals': {race: self.original, other_race: dict(self.original, race_id=other_race)},
            'results': {race: [earlier, equality], other_race: [earlier]},
        })
        slot = freeze._slot(fixture.DAY, race)
        with patch('research.chatgpt_dt_r1.official_history.OfficialHistory') as reader_type:
            reader = reader_type.return_value
            reader._latest.return_value = self.result
            cold = settlement._official_lookups(store, self.private, at)[0]
            reader._prefetch.assert_not_called()
            warm = settlement._official_lookups(store, self.private, at, prefetch_slots={slot})[0]
            reader._prefetch.assert_called_once_with([(store, self.original, [earlier])], at)
            for lookup in (cold, warm):
                original, load, revisions = lookup(race)
                self.assertEqual((original, load(), revisions), (self.original, self.result, ['2' * 64]))
            self.assertEqual(reader._latest.call_count, 2)

    def test_closed_review_waits_for_all_versions_at_its_immutable_clock(self):
        day, at, original, result, record = self.ordered_calibration_record()
        race = result['race_id']
        store = SimpleNamespace(head=fixture.COMMIT, index={
            'originals': {race: original},
            'results': {race: [
                dict(observed_at=(at - timedelta(seconds=1)).isoformat(), evidence_sha256='2' * 64),
                dict(observed_at=at.isoformat(), evidence_sha256='3' * 64),
            ]},
        })
        with (patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=store),
              patch('research.chatgpt_dt_r1.official_history.OfficialHistory') as reader):
            for options in ({'ordered_mc_only': True}, {'matched_days': {}, 'strict_result_clock': True}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'GORICAL_FUTURE_RESULT_CLOCK_PENDING'):
                    settlement.run_settlement('.', day, fixture.COMMIT, self.private, [record], now=lambda: at, **options)
            reader.assert_not_called()
            with patch.object(settlement, 'score_verified') as score:
                settlement.run_settlement('.', day, fixture.COMMIT, self.private, [record], now=lambda: at, matched_days={})
            _, _, revisions = score.call_args.args[2](race)
            self.assertEqual(revisions, ['2' * 64])

    def test_baseline_timing_uses_exact_pinned_result_and_reports_aggregate_only(self):
        revision = self.result['result_revision_evidence_sha256']
        timed = dict(self.result, result_rows=[dict(item, half_lap_seconds=13.5)
                     if item['car'] <= 2 else dict(item, half_lap_seconds=None)
                     for item in self.result['result_rows']])
        error_hypotheses, trajectory = {}, {}

        def score(result, timed_revisions=(revision,)):
            lookup = Mock(return_value=(self.original, result, timed_revisions))
            report = settlement.score_verified(fixture.DAY, [self.baseline_timing_record()],
                lambda _: (self.original, self.result, [revision]), private_pem=self.private,
                at=fixture.CUTOFF + timedelta(minutes=10), official_timing_lookup=lookup,
                error_hypotheses=error_hypotheses, trajectory_coverage=trajectory)
            lookup.assert_called_once_with(fixture.RACE)
            self.assertEqual(report['scores'], self.score()['scores'])
            return report

        report = score(timed)
        half = report['official_half_lap_verification']
        self.assertEqual(trajectory, dict(verified_originals=1, late_half_lap_forecast_races=1,
                                         independent_final_lap_forecast_races=0,
                                         independent_early_half_lap_forecast_races=0,
                                         official_late_half_lap_scored_races=1,
                                         official_late_half_lap_scored_rider_starts=2))
        self.assertEqual(half['coverage'], dict(predicted_races=1, predicted_rider_starts=7,
                                               matched_races=1, matched_rider_starts=2,
                                               missing_official_rider_times=5))
        self.assertEqual(half['mean_absolute_error_seconds'], .5)
        self.assertEqual(half['root_mean_square_error_seconds'], .5)
        self.assertEqual(half['mean_error_seconds'], -.5)
        self.assertEqual(half['empirical_80pct_interval_coverage'], 1)
        observations = error_hypotheses['categories']['observation_error']['missing_measurements']
        self.assertEqual(observations['missing_official_rider_times'], 5)
        self.assertEqual(observations['unobserved_final_back_scored_races'], 1)
        self.assertSetEqual(set(half), {'state', 'measurement_source', 'interval', 'coverage',
                                       'mean_absolute_error_seconds', 'root_mean_square_error_seconds',
                                       'mean_error_seconds', 'empirical_80pct_interval_coverage'})
        variants = (
            (dict(timed, result_source_sha256='8' * 64), [revision]),
            (dict(timed, official_back_leader_car=2), [revision]),
            (dict(timed, result_revision_evidence_sha256='8' * 64), ['8' * 64]),
        )
        for result, revisions in variants:
            with self.subTest(result=result):
                rejected = score(result, revisions)['official_half_lap_verification']
                self.assertEqual(rejected['coverage']['official_timing_binding_held'], 1)
                self.assertEqual(rejected['coverage']['matched_rider_starts'], 0)
                self.assertIsNone(rejected['mean_absolute_error_seconds'])
                self.assertEqual(trajectory['official_late_half_lap_scored_races'], 0)
                self.assertEqual(trajectory['official_late_half_lap_scored_rider_starts'], 0)

    def test_trajectory_counts_authenticate_clock_readbacks_without_result_and_hold_conflicts(self):
        row, raw, proof = self.baseline_timing_record(all_laps=True)

        def with_readback(record, **readbacks):
            metadata, cipher, origin = record
            body = {key: value for key, value in origin.items() if key != 'evidence_sha256'} | readbacks
            return metadata, cipher, dict(body, evidence_sha256=digest(body))

        frozen = (row, raw, proof)
        verified = with_readback(frozen, baseline_final_lap_verified=True, baseline_early_half_lap_verified=True)
        final_only = with_readback(frozen, baseline_final_lap_verified=True)
        early_only = with_readback(frozen, baseline_early_half_lap_verified=True)
        short = with_readback(self.baseline_timing_record(), baseline_final_lap_verified=True,
                              baseline_early_half_lap_verified=True)
        forged = (row, raw, dict(verified[2], evidence_sha256='0' * 64))
        for records, expected in [
            ([verified, verified], (1, 1, 1, 1)),
            ([final_only], (1, 1, 1, 0)),
            ([early_only], (1, 1, 0, 0)),
            ([frozen], (1, 1, 0, 0)),
            ([short], (1, 1, 0, 0)),
            ([forged], (0, 0, 0, 0)),
            ([verified, final_only], (0, 0, 0, 0)),
        ]:
            with self.subTest(expected=expected):
                trajectory = {}
                options = dict(private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10))
                lookup = lambda _: (self.original, None, [])
                report = settlement.score_verified(fixture.DAY, records, lookup, **options,
                                                   trajectory_coverage=trajectory)
                self.assertEqual(report, settlement.score_verified(fixture.DAY, records, lookup, **options))
                self.assertEqual(trajectory, dict(zip((
                    'verified_originals', 'late_half_lap_forecast_races', 'independent_final_lap_forecast_races',
                    'independent_early_half_lap_forecast_races', 'official_late_half_lap_scored_races',
                    'official_late_half_lap_scored_rider_starts',
                ), (*expected, 0, 0), strict=True)))

        for minute, expected_count in ((3, 0), (4, 1)):
            with self.subTest(minute=minute):
                trajectory = {}
                settlement.score_verified(fixture.DAY, [verified], lambda _: (self.original, None, []),
                    private_pem=self.private, at=fixture.START + timedelta(minutes=minute),
                    trajectory_coverage=trajectory)
                self.assertEqual(trajectory['late_half_lap_forecast_races'], expected_count)
                self.assertEqual(trajectory['independent_final_lap_forecast_races'], expected_count)
                self.assertEqual(trajectory['independent_early_half_lap_forecast_races'], expected_count)

    def test_daily_first_home_uses_only_the_witnessed_crossing_and_reviewed_result_revision(self):
        def source(race, at):
            base = self.producer.source(race, at)
            base.card['context'].update(lap_m=400, straight_m=55)
            return freeze.OfficialInputs(base.card, base.history, {
                'original_meta': self.original, 'target': {'source_sha256': '5' * 64},
            }, fixture.matched_source_proof())

        self.producer.folder = self.producer.folder.with_name('first-home')
        with patch.object(freeze, '_official_programmed_distance', return_value=(2025, 5)):
            self.producer.freeze_day(source=source, config=SimulationConfig(), collect_first_home_trial=True)
        path, = self.producer.folder.iterdir()
        raw = path.read_bytes()
        payload = freeze.codec.decrypt_evidence(raw, self.private)
        trial = payload['first_home_trial']
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest())
        body = {key: value for key, value in self.proof.items() if key != 'evidence_sha256'} | row
        readback = [dict(p, evidence_sha256=digest(p)) for p in (
            body | {'first_home_trial_sha256': trial['trial_sha256']}, body,
        )]
        for rider in self.result['riders']:
            rider['official_registration_id'] = rider['official_registration_id'].zfill(6)
        car, registration = 3, self.result['riders'][2]['official_registration_id']
        annotation = dict(
            race_id=fixture.RACE, phase='FIRST_HOME_CROSSING', source='reviewed_video', car=car,
            registration_id=registration, cutoff_at=fixture.CUTOFF.isoformat(),
            official_original_sha256=self.original['evidence_sha256'],
            result_revision_sha256=self.result['result_revision_evidence_sha256'],
            observed_at=(fixture.CUTOFF + timedelta(minutes=4)).isoformat(),
            reviewed_at=(fixture.CUTOFF + timedelta(minutes=8)).isoformat(),
            source_url='https://example.invalid/approved-fixture', source_sha256='5' * 64, review_sha256='6' * 64,
        )
        approved = patch('race_ai.gorical.checkpoint_annotations._APPROVED_VIDEO_DERIVATIVES',
                         {annotation['source_sha256']})
        approved.start()
        self.addCleanup(approved.stop)
        report = self.score(records=[(row, raw, readback[0])] * 2,
                            first_home_observations=('a' * 64, (annotation,)))
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['counts']['duplicate_records_ignored'], 1)
        first_home = report['first_home_crossing']
        self.assertEqual(first_home['coverage'], {'trial_records': 1, 'scored': 1})
        self.assertAlmostEqual(first_home['scores']['model']['log_loss'],
                               settlement.race_metrics(trial['leader'], [car])['log_loss'])
        self.assertAlmostEqual(first_home['scores']['uniform']['log_loss'],
                               settlement.race_metrics(dict.fromkeys(trial['leader'], 1 / 7), [car])['log_loss'])
        for proof, reviewed, expected in (
            (readback[0], (dict(annotation, phase='INITIAL'),), 'observation_held'),
            (readback[0], (dict(annotation, result_revision_sha256='4' * 64),), 'observation_held'),
            (readback[0], (), 'observation_missing'),
            (readback[1], (annotation,), 'trial_unverified'),
        ):
            with self.subTest(expected=expected):
                candidate = self.score(records=[(row, raw, proof)],
                                       first_home_observations=('a' * 64 if reviewed else None, reviewed))
                self.assertEqual(candidate['counts']['scored'], 1)
                self.assertEqual(candidate['first_home_crossing']['coverage'], {'trial_records': 1, expected: 1})
                self.assertIsNone(candidate['first_home_crossing']['scores'])
        conflict = self.score(records=[(row, raw, proof) for proof in readback],
                              first_home_observations=('a' * 64, (annotation,)))
        self.assertNotIn('first_home_crossing', conflict)

        store = SimpleNamespace(head=fixture.COMMIT, read=Mock())
        lookup = lambda _: (self.original, self.result, [annotation['result_revision_sha256']])
        at = fixture.CUTOFF + timedelta(minutes=10)
        with (patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=store),
              patch.object(settlement, '_official_lookups', return_value=(lookup, lookup, lookup)),
              patch.object(settlement, 'load_observations', return_value=('a' * 64, (annotation,))) as observations):
            retained = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private,
                                                 [(row, raw, readback[0])], now=lambda: at)
            observations.assert_called_once_with('.', fixture.DAY, as_of=at)
            self.assertEqual(retained['first_home_crossing'], first_home)
            observations.side_effect = ValueError('fixture packet rejected')
            held = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private,
                                             [(row, raw, readback[0])], now=lambda: at)
            self.assertEqual(held['counts']['scored'], 1)
            self.assertTrue(held['first_home_crossing']['observation_packet_held'])
            self.assertEqual(held['first_home_crossing']['coverage'], {'trial_records': 1, 'observation_missing': 1})

    def test_live_timing_and_rank_share_one_authenticated_result_replay(self):
        verified = dict(self.result, source_verified_at=fixture.START.isoformat())
        timed = dict(verified, result_rows=[dict(item, half_lap_seconds=13.0) for item in verified['result_rows']])
        versions = [dict(evidence_sha256=verified['result_revision_evidence_sha256'],
                         observed_at=verified['result_at'])]
        store = SimpleNamespace(repo='.', head=fixture.COMMIT, day=fixture.DAY, index={
            'originals': {fixture.RACE: self.original}, 'results': {fixture.RACE: versions},
        }, read=Mock(return_value=self.matching_baseline()))
        with (patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=store),
              patch('research.chatgpt_dt_r1.official_history._project_authenticated',
                    return_value=((verified, None, None), {}, {})) as admitted,
              patch('research.chatgpt_dt_r1.official_history._with_half_laps',
                    return_value=(timed, None, None)) as measured):
            report = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private,
                [self.baseline_timing_record()], now=lambda: fixture.CUTOFF + timedelta(minutes=10))
        self.assertEqual(report['counts']['scored'], 1)
        self.assertEqual(report['official_half_lap_verification']['coverage']['matched_rider_starts'], 7)
        admitted.assert_called_once()
        measured.assert_called_once()

    def test_baseline_timing_failure_or_absence_never_changes_ordinary_rank(self):
        lookup = Mock()
        revision = self.result['result_revision_evidence_sha256']
        ordinary = self.score()
        for variant, expected, has_ordinary_result in (
            ([(self.row, self.raw, self.proof)], None, True),
            ([self.baseline_timing_record(malformed=True)], 'baseline_timing_evidence_held', True),
            ([self.baseline_timing_record()], 'official_result_unavailable', False),
        ):
            with self.subTest(counter=expected):
                result = self.result if has_ordinary_result else None
                diagnostics = {}
                report = settlement.score_verified(fixture.DAY, variant,
                    lambda _: (self.original, result, [revision]), private_pem=self.private,
                    at=fixture.CUTOFF + timedelta(minutes=10), official_timing_lookup=lookup,
                    error_hypotheses=diagnostics)
                if expected is None:
                    self.assertEqual(report, ordinary)
                else:
                    self.assertEqual(report['official_half_lap_verification']['coverage'][expected], 1)
                self.assertEqual(report['counts']['scored'], int(has_ordinary_result))
                if expected == 'baseline_timing_evidence_held':
                    measures = diagnostics['categories']['observation_error']['missing_measurements']
                    self.assertEqual(measures['held_half_lap_scored_races'], 1)
                    self.assertEqual(measures['unobserved_half_lap_scored_races'], 0)
        lookup.assert_not_called()

    def test_baseline_timing_overflow_isolated_from_ordinary_rank(self):
        revision = self.result['result_revision_evidence_sha256']
        timed = dict(self.result, result_rows=[dict(item, half_lap_seconds=13.0)
                                             for item in self.result['result_rows']])
        ordinary = self.score()
        for seconds in (1e308, 10 ** 400):
            with self.subTest(time_type=type(seconds)):
                lookup = Mock(return_value=(self.original, timed, [revision]))
                report = settlement.score_verified(
                    fixture.DAY, [self.baseline_timing_record(extreme_seconds=seconds)],
                    lambda _: (self.original, self.result, [revision]), private_pem=self.private,
                    at=fixture.CUTOFF + timedelta(minutes=10), official_timing_lookup=lookup)
                self.assertEqual(report['scores'], ordinary['scores'])
                self.assertEqual(report['official_half_lap_verification']['coverage']['baseline_timing_evidence_held'], 1)
                lookup.assert_not_called()

    def test_matched_only_does_not_read_or_report_baseline_timing(self):
        lookup = Mock()
        primary = Mock(return_value=(self.original, self.result, [self.result['result_revision_evidence_sha256']]))
        report = settlement.score_verified(fixture.DAY, [self.baseline_timing_record(matched=True)],
            primary, private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10), matched_days={},
            official_timing_lookup=lookup, official_paired_lookup=lookup)
        self.assertEqual(report['counts']['scored'], 1)
        self.assertNotIn('official_half_lap_verification', report)
        lookup.assert_not_called()
        primary.assert_called_once_with(fixture.RACE)

    def test_pace_trial_scores_only_the_same_pinned_timing_result(self):
        payload = freeze.codec.decrypt_evidence(self.raw, self.private)
        source = self.producer.source(fixture.RACE, payload['input_at'])
        payload['forecast'] = predict(source.card, source.history,
                                      seed=freeze.seed_for(fixture.RACE), config=SimulationConfig())
        payload['forecast_sha256'] = digest(payload['forecast'])
        payload['ticket_selection'] = freeze.make_selection(payload['forecast'])
        registration = dict(REGISTERED, minimum_paired_jst_days=4, minimum_paired_races=100)
        registration['evidence_sha256'] = digest(registration)
        payload['pace_trial'] = make_pace_trial(registration, source, payload['forecast'],
                                               prediction_at=payload['source_read_at'], predict=predict)
        payload['baseline_half_lap_times'] = payload['pace_trial']['baseline_half_lap_times']
        raw = freeze.codec.seal_evidence(payload, self.public, fixture.DAY, payload['seal_started_at'])
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest())
        proof_fields = {key: value for key, value in self.proof.items() if key != 'evidence_sha256'}
        proof_fields['cipher_sha256'] = row['cipher_sha256']
        revision = self.result['result_revision_evidence_sha256']
        timed = dict(self.result, result_rows=[dict(item, half_lap_seconds=13.0) for item in self.result['result_rows']])
        registry = Mock(return_value=registration)

        def score_with_timing(timing, independent_trial_sha=None, *, pace_only=False):
            proof = dict(proof_fields)
            if independent_trial_sha is not None:
                proof['pace_trial_sha256'] = independent_trial_sha
            proof['evidence_sha256'] = digest(proof)
            lookup = Mock(return_value=(self.original, timing, [revision]))
            report = settlement.score_verified(fixture.DAY, [(row, raw, proof)],
                lambda _: (self.original, self.result, [revision]), private_pem=self.private,
                at=fixture.CUTOFF + timedelta(minutes=10), pace_registration_lookup=registry,
                official_timing_lookup=lookup, pace_only=pace_only)
            lookup.assert_called_once_with(fixture.RACE)
            return report

        held = score_with_timing(timed)
        self.assertEqual(held['counts']['scored'], 1)
        self.assertEqual(held['pace_prospective']['holds']['pace_independent_readback_held'], 1)
        self.assertEqual(held['pace_prospective']['cohorts'], [])
        sha = payload['pace_trial']['trial_sha256']
        accepted = score_with_timing(timed, sha)
        self.assertEqual(accepted['counts']['scored'], 1)
        [pace] = accepted['pace_prospective']['cohorts']
        self.assertEqual((pace['paired_races'], pace['paired_rider_starts']), (1, 7))
        self.assertEqual(accepted['official_half_lap_verification']['coverage']['matched_rider_starts'], 7)
        registry.assert_called_once_with(fixture.COMMIT, fixture.DAY, fixture.CODE)
        pace_only = score_with_timing(timed, sha, pace_only=True)
        self.assertNotIn('official_half_lap_verification', pace_only)
        self.assertEqual(pace_only['pace_prospective'], accepted['pace_prospective'])
        changed = score_with_timing(dict(timed, result_source_sha256='8' * 64), sha)
        self.assertEqual(changed['counts']['scored'], 1)
        self.assertEqual(changed['pace_prospective']['holds']['official_timing_binding_held'], 1)
        [pace] = changed['pace_prospective']['cohorts']
        self.assertEqual(pace['paired_races'], 0)

    def matched_record(self, *, point_mass=False, all_arms=False):
        payload = freeze.codec.decrypt_evidence(self.raw, self.private)
        arms = fixture.matched_arms(payload['forecast'])
        if point_mass:
            for market, ticket in (('trifecta', '1-2-3'), ('exacta', '1-2')):
                arms['dt_r1'][market] = {key: int(key == ticket) for key in arms['dt_r1'][market]}
        if all_arms:
            from research.chatgpt_dt_r1 import gorione, public_shortlists

            arms['dt_r1'].update(model_id=public_shortlists.MODEL, model_sha256=public_shortlists.MODEL_SHA)
            arms['codex'] = dict(arms['dt_r1'], model_id='fixture-codex')
            arms['gorione'] = dict(arms['dt_r1'], model_sha256=gorione.MODEL_SHA,
                                   model_file_sha256=gorione.MODEL_FILE_SHA)
        payload['matched_inputs'] = freeze.make_matched_inputs(
            payload, fixture.matched_source_proof(), arms, payload['source_read_at'])
        raw = freeze.codec.seal_evidence(payload, self.public, fixture.DAY, payload['seal_started_at'])
        row = dict(self.row, cipher_sha256=sha256(raw).hexdigest())
        proof = dict(self.proof, cipher_sha256=row['cipher_sha256'])
        proof['evidence_sha256'] = digest({key: value for key, value in proof.items() if key != 'evidence_sha256'})
        return row, raw, proof

    def test_same_input_laws_wait_then_score_on_the_same_official_field(self):
        records = [self.matched_record()]
        reserved = settlement.score_verified(fixture.DAY, records, lambda _: (self.original, None, ()),
            private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10))
        self.assertEqual(reserved['comparison']['prepared_races'], 1)
        self.assertEqual(reserved['comparison']['eligible_matches'], 0)
        self.assertEqual(reserved['comparison']['status'], 'HELD_OFFICIAL_RESULTS_FOR_MATCHED_ORIGINALS')
        ready = dict(self.result, source_attestation_sha256='d' * 64,
                     source_verified_at=fixture.START.isoformat())
        score = self.score(records=records, result=ready)['comparison']
        self.assertEqual(score['eligible_matches'], 1)
        self.assertEqual(score['status'], 'MATCHED_PROSPECTIVE_MODELS_SCORED')
        dt, = score['model_comparisons']
        self.assertEqual(dt['arm'], 'dt_r1')
        self.assertEqual(dt['paired_races'], 1)
        for market in ('trifecta', 'exacta'):
            metrics = dt['scores'][market]
            self.assertEqual(metrics['gorical'], metrics['existing'])
            self.assertEqual(metrics['gorical_minus_existing_log_loss'], 0)
        held = self.score(records=records, result=dict(ready, source_attestation_sha256='e' * 64))
        self.assertEqual(held['counts']['scored'], 1)
        self.assertEqual(held['comparison']['eligible_matches'], 0)
        self.assertEqual(held['comparison']['coverage']['official_input_proof_mismatch'], 1)

    def test_common_period_counts_only_complete_same_race_arms(self):
        from race_ai.gorical.pairing import ARMS
        from research.chatgpt_dt_r1 import gorione

        ready = dict(self.result, source_attestation_sha256='d' * 64, source_verified_at=fixture.START.isoformat())
        mismatch = dict(ready, source_attestation_sha256='e' * 64)
        with patch.object(gorione, 'FIRST_DAY', fixture.DAY):
            full = self.matched_record(all_arms=True)
            partial = self.matched_record()
            for record, official, expected_prepared, expected_pairs in (
                (partial, ready, 0, 0), (full, None, 1, 0), (full, mismatch, 1, 0), (full, ready, 1, 1),
            ):
                with self.subTest(all_arms=record is full, official=official is not None,
                                  matches=official is ready):
                    def lookup(_):
                        return self.original, official, (() if official is None else ('2' * 64,))

                    at = fixture.CUTOFF + timedelta(minutes=10)
                    report_before = settlement.score_verified(fixture.DAY, [record], lookup,
                        private_pem=self.private, at=at, matched_days={})
                    matched, common = {}, {}
                    report = settlement.score_verified(fixture.DAY, [record], lookup,
                        private_pem=self.private, at=at, matched_days=matched, common_matched_days=common)
                    self.assertEqual(report_before, report)
                    common = common[fixture.DAY]
                    self.assertEqual(common['prepared_races'], expected_prepared)
                    self.assertEqual(len(common['pairs']), expected_pairs)
                    if expected_pairs:
                        (version, markets), = common['pairs']
                        self.assertEqual({arm for arm, *_ in markets}, set(ARMS))
                        for key, pairs in markets.items():
                            self.assertEqual({market: [pair] for market, pair in pairs.items()},
                                             matched[fixture.DAY][version, *key])

    def test_common_period_requires_distinct_period_sinks_and_rejects_duplicate_day(self):
        options = dict(private_pem=self.private, at=fixture.START)
        same = {}
        for kwargs in (dict(common_matched_days={}), dict(matched_days=same, common_matched_days=same),
                       dict(matched_days={}, common_matched_days={fixture.DAY: {}}),
                       dict(matched_days={fixture.DAY: {}}, common_matched_days={})):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                settlement.score_verified(fixture.DAY, (), Mock(), **options, **kwargs)

    def test_period_keeps_one_pair_and_rescores_a_corrected_official_order(self):
        record = self.matched_record(point_mass=True)
        ready = dict(self.result, source_attestation_sha256='d' * 64, source_verified_at=fixture.START.isoformat())
        updated = dict(ready, result_revision_evidence_sha256='5' * 64, result_source_sha256='8' * 64,
                       result_rows=deepcopy(ready['result_rows']))
        updated['result_rows'][0]['rank'], updated['result_rows'][1]['rank'] = 2, 1
        at = fixture.CUTOFF + timedelta(minutes=10)
        evaluations = []
        for official, revisions in ((ready, ['2' * 64]), (updated, ['2' * 64, '5' * 64])):
            collected = {}
            report = settlement.score_verified(fixture.DAY, [record, record],
                lambda _: (self.original, official, revisions), private_pem=self.private, at=at,
                matched_days=collected)
            self.assertEqual(report['comparison']['eligible_matches'], 1)
            self.assertEqual(report['counts']['duplicate_records_ignored'], 1)
            market, = collected[fixture.DAY].values()
            pair, = market['trifecta']
            evaluations.append((report['evaluation_sha256'], pair[1]['hit1'], pair[1]['log_loss']))
        self.assertNotEqual(evaluations[0][0], evaluations[1][0])
        self.assertEqual([row[1] for row in evaluations], [1, 0])
        self.assertLess(evaluations[0][2], evaluations[1][2])

    def test_period_skips_nonpaired_lookups_but_keeps_conflict_detection(self):
        regular = self.row, self.raw, self.proof
        lookup = Mock()
        at = fixture.CUTOFF + timedelta(minutes=10)
        collected = {}
        report = settlement.score_verified(fixture.DAY, [regular], lookup,
            private_pem=self.private, at=at, matched_days=collected)
        lookup.assert_not_called()
        self.assertEqual(report['counts']['verified_unmatched_skipped'], 1)
        self.assertFalse(collected[fixture.DAY])
        report = settlement.score_verified(fixture.DAY, [regular, self.matched_record()],
            Mock(return_value=(self.original, None, ())), private_pem=self.private, at=at, matched_days={})
        self.assertEqual(report['coverage']['conflicting_verified_slot'], 1)
        self.assertEqual(report['counts']['verified_unmatched_skipped'], 0)
        self.assertEqual(report['comparison']['eligible_matches'], 0)

    def test_period_does_not_count_an_origin_after_the_shared_clock(self):
        lookup = Mock()
        collected = {}
        report = settlement.score_verified(fixture.DAY, [self.matched_record()], lookup,
            private_pem=self.private, at=fixture.START + timedelta(minutes=1), matched_days=collected)
        lookup.assert_not_called()
        self.assertEqual(report['counts']['verified_originals'], 0)
        self.assertEqual(report['coverage']['origin_after_comparison_clock'], 1)
        self.assertFalse(collected[fixture.DAY])

    def test_pinned_index_preserves_held_revisions_and_checks_original_before_read(self):
        altered = dict(self.original, evidence_sha256='f' * 64)
        store = SimpleNamespace(head=fixture.COMMIT, index={
            'originals': {fixture.RACE: altered},
            'results': {fixture.RACE: [{'evidence_sha256': '2' * 64, 'observed_at': self.result['result_at']}]},
        })
        reader = Mock()
        reader._latest.side_effect = ValueError('held by authenticated official reader')
        pairs = [(self.row, self.raw, self.proof)]
        now = lambda: fixture.CUTOFF + timedelta(minutes=10)
        with (
            patch('race_ai.keirin_official_nationwide_records.RecordStore', return_value=store),
            patch('research.chatgpt_dt_r1.official_history.OfficialHistory', return_value=reader),
        ):
            first = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private, pairs, now=now)
            self.assertEqual(first['coverage']['official_original_mismatch'], 1)
            reader._latest.assert_not_called()
            store.index['originals'][fixture.RACE] = self.original
            second = settlement.run_settlement('.', fixture.DAY, fixture.COMMIT, self.private, pairs, now=now)
        self.assertEqual(second['counts']['result_revisions_in_index'], 1)
        self.assertEqual(second['coverage']['official_result_archive_or_admission_held'], 1)
        reader._latest.assert_called_once()

    def test_late_or_tampered_origin_never_opens_official_results(self):
        late = dict(self.proof, latest_server_evidence_at=(fixture.START + timedelta(minutes=6)).isoformat())
        late['evidence_sha256'] = digest({key: value for key, value in late.items() if key != 'evidence_sha256'})
        for proof in (late, dict(self.proof, evidence_sha256='7' * 64)):
            with self.subTest(proof=proof['evidence_sha256']):
                def refused(_):
                    self.fail('Unverified input opened official results')
                report = settlement.score_verified(fixture.DAY, [(self.row, self.raw, proof)], refused,
                    private_pem=self.private, at=fixture.CUTOFF + timedelta(minutes=10))
                self.assertEqual(report['counts']['verified_originals'], 0)
                self.assertEqual(report['coverage']['origin_or_cipher_held'], 1)


if __name__ == '__main__':
    unittest.main()
