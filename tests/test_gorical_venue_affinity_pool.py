from copy import deepcopy
from math import fsum
import json
import unittest
from unittest.mock import patch

from race_ai.gorical import venue_affinity as producer, venue_affinity_pool as pool, venue_affinity_split as split
from research.chatgpt_dt_r1.policy import digest


class RetainedVenueAffinityPoolTests(unittest.TestCase):
    def fixture(self):
        frames = dict(zip(split.EVAL_DAYS, (41, 69, 34, 53), strict=True))
        originals = {day: [[f'{day.replace("-", "")}{venue:02d}01', digest([day, venue])]
                           for venue in range(11, 11 + count)] for day, count in frames.items()}
        pins = dict(scope=split.SCOPE, archive_commit=split.ARCHIVE_PIN,
                    training_manifest_sha256=split.TRAINING_MANIFEST_SHA256,
                    evaluation_manifest_sha256=digest(originals), preliminary_study_sha256=split.PRELIMINARY_STUDY_SHA256)
        registration = digest(pins)
        packets, reference_scores = [], []
        for day, frame in frames.items():
            for offset in range(0, frame, producer._RETAINED_SHARD_SIZE):
                selection = originals[day][offset:offset + producer._RETAINED_SHARD_SIZE]
                race_id = selection[0][0]
                revision = digest([race_id, 'result'])
                hit = len(reference_scores) % 2
                trifecta = dict(hit1=hit, hit2=1, hit4=1, hit9=1, hit12=1,
                                log_loss=1.0 + hit, brier=.6 if hit else .9, confidence=.52 if hit else .51)
                ranks = dict(first=hit, second=1, third=0, top3_captured=2)
                points = [(.52, 1), (.8, 1), (1., 1), (.2, 0), (.1, 0)] if hit else [
                    (.51, 0), (.8, 1), (1., 1), (.2, 1), (.1, 0)]
                score = (trifecta, ranks, points)
                reference_scores.append(score)
                paired = dict(schema=producer._RETAINED_PAIRS_SCHEMA, day=day, selected_originals=selection,
                              cases=[dict(race_id=race_id, result_revision_sha256=revision,
                                          modes={mode: producer._retained_case_score(score) for mode in producer._MODES})])
                report = dict(schema=producer.SCHEMA, day=day, scope=split.SCOPE, archive_commit=split.ARCHIVE_PIN,
                              sample_registration_sha256=registration, model_version=producer.MODEL_VERSION,
                              trials=producer.SimulationConfig().trials, history_days=producer.EXTENDED_RESEARCH_LOOKBACK_DAYS,
                              modes=list(producer._MODES), production_model_changed=False,
                              history_policy='FIXED_PRE_EVALUATION_OFFICIAL_RESULTS_BY_ORIGINAL_T15',
                              retained_sample=dict(pins, day=day, fit_first_day=split.TRAIN_DAYS[0],
                                                   fit_last_day=split.TRAIN_DAYS[-1], training_index_candidates=277,
                                                   fit_result_revisions_strictly_before='2026-12-02T00:00:00+09:00',
                                                   evaluation_original_candidates=frames, independent_future_races=0,
                                                   selected_originals_sha256=digest(originals[day])),
                              retained_shard=dict(index=offset // 24, size=24, total_shards=(frame + 23) // 24,
                                                  selected_originals_sha256=digest(selection)),
                              counts=dict(frame=frame, selected=len(selection), source_held=0,
                                          geographic_provenance_held=0, result_held=len(selection) - 1,
                                          scored=1, simulations=len(selection)),
                              nationwide_fallback_races=dict(circumference=0, venue=1, hierarchical=0),
                              frozen_forecasts_sha256=digest([race_id, 'forecast']),
                              official_outcomes_sha256=digest([[race_id, revision]]))
                packets.append(dict(report=report, retained_paired_scores=paired))
        return frames, pins['evaluation_manifest_sha256'], packets, reference_scores

    def test_pool_matches_unsharded_metrics_and_exposes_only_safe_denominators(self):
        frames, manifest, packets, rows = self.fixture()
        with patch.object(pool, 'EVALUATION_MANIFEST_SHA256', manifest):
            report = pool.pool_retained_venue_affinity(reversed(packets))
            self.assertEqual(report, pool.pool_retained_venue_affinity(packets))
        expected = producer._summary(rows)
        self.assertEqual(report['metrics']['current']['trifecta'], expected['trifecta'])
        self.assertEqual(report['metrics']['current']['finish_counts'], expected['finish_counts'])
        self.assertAlmostEqual(report['metrics']['current']['top3_brier'], expected['top3_brier'])
        self.assertAlmostEqual(report['metrics']['current']['top3_ece_10_equal_width'], expected['top3_ece_10_equal_width'])
        self.assertEqual(report['counts']['selected'], sum(frames.values()))
        self.assertEqual(report['counts']['scored'], 10)
        self.assertEqual(report['counts']['source_held'], 0)
        self.assertEqual(report['by_day'][split.EVAL_DAYS[0]]['scored'], 2)
        self.assertEqual(report['hit1_vs_current']['nationwide'],
                         dict(gains=0, losses=0, delta_ci95_by_jst_day=[0.0, 0.0]))
        self.assertEqual(report['hit1_vs_nationwide']['venue'],
                         dict(gains=0, losses=0, delta_ci95_by_jst_day=[0.0, 0.0]))
        self.assertEqual(report['nationwide_fallback_races']['venue'], 10)
        raw = json.dumps(report)
        for packet in packets:
            case, = packet['retained_paired_scores']['cases']
            self.assertNotIn(case['race_id'], raw)
            self.assertNotIn(case['result_revision_sha256'], raw)
        self.assertAlmostEqual(report['metrics']['current']['trifecta']['log_loss'],
                               fsum(row[0]['log_loss'] for row in rows) / len(rows))

    def test_withholds_public_metrics_below_producer_minimum(self):
        _, manifest, packets, _ = self.fixture()
        for packet in packets[4:]:
            private, report = packet['retained_paired_scores'], packet['report']
            private['cases'].clear()
            report['counts']['scored'] -= 1
            report['counts']['result_held'] += 1
            report['nationwide_fallback_races']['venue'] = 0
            report['official_outcomes_sha256'] = digest([])
        with patch.object(pool, 'EVALUATION_MANIFEST_SHA256', manifest):
            report = pool.pool_retained_venue_affinity(packets)
        self.assertEqual(report['counts']['scored'], 4)
        self.assertNotIn('metrics', report)
        self.assertNotIn('hit1_vs_current', report)
        self.assertNotIn('hit1_vs_nationwide', report)

    def test_holds_incomplete_duplicate_mismatched_and_malformed_packets(self):
        _, manifest, packets, _ = self.fixture()
        with patch.object(pool, 'EVALUATION_MANIFEST_SHA256', manifest):
            for invalid in (packets[:-1], [packets[0], *packets[:-1]]):
                with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_AFFINITY_POOL'):
                    pool.pool_retained_venue_affinity(invalid)
            for edit in (
                lambda packet: packet['report'].update(sample_registration_sha256='f' * 64),
                lambda packet: packet['report'].update(trifecta={'current': {'hit1': 9}}),
                lambda packet: packet['report']['retained_sample'].update(selected_originals_sha256='f' * 64),
                lambda packet: packet['retained_paired_scores']['selected_originals'][0].__setitem__(1, 'f' * 64),
                lambda packet: packet['retained_paired_scores']['cases'][0].update(result_revision_sha256='f' * 64),
                lambda packet: packet['retained_paired_scores']['cases'][0]['modes'].pop('current'),
                lambda packet: packet['retained_paired_scores']['cases'][0]['modes']['current']['trifecta'].update(hit1=True),
                lambda packet: packet['retained_paired_scores']['cases'][0]['modes']['current']['top3_calibration_bins'].update(
                    extra=dict(count=1, residual_sum=0., squared_error_sum=0.)),
            ):
                invalid = deepcopy(packets)
                edit(invalid[0])
                with self.assertRaisesRegex(ValueError, 'GORICAL_VENUE_AFFINITY_POOL'):
                    pool.pool_retained_venue_affinity(invalid)
