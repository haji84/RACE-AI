"""Combine authenticated aggregate receipts for the two frozen 2026-11-30 forecast batches."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def load(path):
    raw = path.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def merge(primary, supplement, coverage):
    day = coverage['day_jst']
    registered = coverage['registered_races']
    require(day == primary['day_jst'] == supplement['day_jst'] == '2026-11-30', 'DAY')
    require(registered == primary['registered_races'] == supplement['registered_races'] == 35, 'REGISTRY')
    require(primary['model_id'] == supplement['model_id'] == 'chatgpt-dt-r1' and
            primary['model_sha256'] == supplement['model_sha256'] and
            primary['selection_policy'] == supplement['selection_policy'], 'MODEL_AND_POLICY')
    require(primary['forecast_cipher_sha256'] == coverage['primary_cipher_sha256'] and
            supplement['forecast_cipher_sha256'] == coverage['supplement_cipher_sha256'] and
            primary['rescore_producer_run_id'] == '46284792196' and
            supplement['producer_run_id'] == '46307326639', 'ORIGINALS')
    require(coverage['supplement_excludes_normal_originals'] is True and
            coverage['normal_original_refs_unchanged'] == coverage['primary_frozen_forecasts'] and
            coverage['combined_forecasts'] == registered and
            coverage['target_results_read_before_forecast'] == primary['target_result_reads_before_freeze'] == 0,
            'RESULT_BLIND_PARTITION')
    cohorts = {'official_30': primary, 'public_two_source_5': supplement}
    for receipt, frozen_key, expected, states in (
            (primary, 'primary_frozen_forecasts', 30, ('HOLD_NO_VERIFIED_COMMON_RACE', 'RESULT_BLIND_DAY_SCORED')),
            (supplement, 'additional_frozen_forecasts', 5,
             ('HOLD_NO_CORROBORATED_COMMON_RACE', 'LINE_HOLD_PUBLIC_RESULTS_SCORED'))):
        count = receipt['common_scorable']
        require(type(count) is int and 0 <= count <= receipt['forecast_races'] == coverage[frozen_key] == expected,
                'COHORT_COUNTS')
        require(receipt['state'] == states[bool(count)], 'COHORT_STATUS')
        require(sum(receipt['adaptive_point_counts'].values()) == expected, 'COHORT_POINTS')

    points = sum((Counter(receipt['adaptive_point_counts']) for receipt in cohorts.values()), Counter())
    require(dict(points) == coverage['adaptive_point_counts'] and
            sum(int(k) * amount for k, amount in points.items()) == coverage['adaptive_total_points'],
            'FROZEN_ADAPTIVE_POINTS')
    scored = {name: receipt['common_scorable'] for name, receipt in cohorts.items()}
    common = sum(scored.values())

    def metric(key, size=None):
        hits = 0
        for receipt in cohorts.values():
            row = receipt[key] if size is None else receipt[key][str(size)]
            n = receipt['common_scorable']
            require(type(row['hits']) is int and 0 <= row['hits'] <= n, 'METRIC_COUNTS')
            expected = row['hits'] / n if n else None
            require(row['predicted_rate'] == expected, 'METRIC_RATE')
            hits += row['hits']
        return dict(hits=hits, scored=common, rate=hits / common if common else None)

    return dict(schema='DT_R1_20261130_RESULT_BLIND_ALL_RACE_REVIEW_V1', day_jst=day,
                state='ALL_35_SCORED' if common == registered else ('PARTIAL' if common else 'HOLD_NO_RESULTS'),
                registered_races=registered, forecast_races=registered, scored_races=common,
                unscored_races=registered - common, scored_by_source=scored,
                unscored_by_source={name: receipt['forecast_races'] - scored[name]
                                    for name, receipt in cohorts.items()},
                model_id=primary['model_id'], model_sha256=primary['model_sha256'],
                selection_policy=primary['selection_policy'], target_results_read_before_forecast=0,
                trifecta={str(k): metric('trifecta', k) for k in (1, 2, 4, 9, 12)},
                exacta={str(k): metric('exacta', k) for k in (1, 2)}, adaptive_trifecta=metric('adaptive_trifecta'),
                adaptive_total_points=coverage['adaptive_total_points'], adaptive_point_counts=dict(points),
                official_result_archive=primary['result_archive_commit'],
                corroborated_result_archive=supplement['result_snapshot_commit'],
                supplement_result_states=supplement['result_states'],
                supplemental_cutoff_evidence=supplement['cutoff_evidence'],
                supplement_fixed_prefix_shortfalls=supplement['fixed_prefix_shortfalls'],
                formal_three_way_races=0, production_promoted=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('primary', 'supplement', 'coverage'):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    (primary, primary_sha), (supplement, supplement_sha), (coverage, coverage_sha) = (
        load(path) for path in (args.primary, args.supplement, args.coverage))
    print(json.dumps(dict(merge(primary, supplement, coverage),
        protected_aggregate_sha256=dict(primary=primary_sha, supplement=supplement_sha, coverage=coverage_sha),
        protected_workflow_runs=dict(primary=primary['workflow_run_id'], supplement=supplement['workflow_run_id'])),
        indent=2, sort_keys=True, allow_nan=False))
