"""Locate the first incorrect position of the frozen public top trifecta."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path

from research.chatgpt_dt_r1 import line_hold_public_score, public_shortlists


POSITIONS = ('first', 'second_after_correct_first', 'third_after_correct_first_two', 'all_correct')


def read_snapshot(path):
    raw = path.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def diagnose(score_path, forecast_path, roster_path, results_path):
    score, score_sha = read_snapshot(score_path)
    if (score['schema'], score['source']) != ('DT_R1_FIRST_PUBLIC_CORROBORATED_DAY_SCORE_V1',
                                              'TWO_PUBLIC_RESULT_SOURCES_CONFIRMED'):
        raise ValueError('PUBLIC_SCORE_RECEIPT')
    forecast, forecast_sha = read_snapshot(forecast_path)
    roster, roster_sha = read_snapshot(roster_path)
    results, results_sha = read_snapshot(results_path)
    if (forecast_sha, roster_sha, results_sha) != (score['forecast_sha256'], score['roster_sha256'],
                                                   score['result_sha256']):
        raise ValueError('PUBLIC_SCORE_SNAPSHOT_HASHES')

    forecast = public_shortlists.checked(forecast)
    day = score['day_jst']
    if forecast['day'] != day or len(forecast['races']) != score['registered_races']:
        raise ValueError('PUBLIC_SCORE_REGISTRY')
    latest = datetime.fromisoformat(score['verified_at'])
    outcomes, checked_at = line_hold_public_score._index_results(results, day, latest)
    rosters = line_hold_public_score._index_roster(roster, day, checked_at)
    counts = Counter(dict.fromkeys(POSITIONS, 0))
    sizes = defaultdict(lambda: Counter(dict.fromkeys(POSITIONS, 0)))
    adaptive_hits = scored_points = 0
    for forecast_row in forecast['races']:
        rid = forecast_row['race_id']
        status, order = line_hold_public_score._result(outcomes.get(rid), forecast_row, checked_at, rosters.get(rid),
                                                       allow_distinct_cutoffs=True)
        if status != 'matched':
            continue
        tickets = forecast_row['tickets']
        first_difference = next((index for index, (picked, actual) in enumerate(zip(tickets[0], order, strict=True))
                                 if picked != actual), 3)
        stage = POSITIONS[first_difference]
        counts[stage] += 1
        sizes[str(len(forecast_row['starter_cars']))][stage] += 1
        adaptive_hits += order in tickets
        scored_points += len(tickets)

    if (sum(counts.values()), counts['all_correct'], adaptive_hits, scored_points) != (
            score['scored_races'], score['public_first_trifecta_hits'], score['adaptive_hits'],
            score['scored_adaptive_points']):
        raise ValueError('PUBLIC_SCORE_RECONCILIATION')
    return dict(schema='DT_R1_PUBLIC_TOP_TRIFECTA_FIRST_ERROR_V1', day_jst=day, verified_at=score['verified_at'],
                publication_pin=score['publication_pin'], result_pin=score['result_pin'],
                public_score_sha256=score_sha, registered_races=score['registered_races'],
                scored_races=score['scored_races'], first_incorrect_position=dict(counts),
                first_incorrect_position_by_starter_count={size: dict(cases) for size, cases in sizes.items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ('score', 'forecast', 'roster', 'results'):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    print(json.dumps(diagnose(args.score, args.forecast, args.roster, args.results), indent=2, sort_keys=True))
