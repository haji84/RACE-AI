"""Count previous joint starts for current lineup pairs, without target outcomes."""

from collections import Counter
from datetime import date, timedelta
from itertools import combinations
import json
from pathlib import Path
import sys

from research.chatgpt_dt_r1.data import PINNED_SOURCE_SHA256, input_digest, load_archives


START = date(2026, 4, 1)
END = date(2026, 4, 30)
WINDOWS = (7, 30, 60)
REPETITIONS = (1, 2, 4)
PAIR_TYPES = ('ordered_adjacent', 'same_line_unordered')
OUTCOME_KEYS = {'finish', 'result_rows', 'result_status', 'top3', 'archived_weather'}


def lineup_pairs(card):
    assert not OUTCOME_KEYS.intersection(card)
    if not card['field_supported'] or not card['lines_known'] or not card['lines_applicable']:
        return {pair_type: (0, ()) for pair_type in PAIR_TYPES}
    identities = {rider['car']: rider['identity_key'] for rider in card['riders']
                  if rider['identity_usable'] and rider['identity_key']}
    assert len(identities) == len(set(identities.values()))
    groups = card['line_groups']
    assert sorted(car for group in groups for car in group) == sorted(rider['car'] for rider in card['riders'])
    pairs = {
        'ordered_adjacent': [pair for group in groups for pair in zip(group, group[1:])],
        'same_line_unordered': [pair for group in groups for pair in combinations(group, 2)],
    }
    counts = {}
    for pair_type, car_pairs in pairs.items():
        matched = [(identities[front], identities[rear]) for front, rear in car_pairs
                   if front in identities and rear in identities]
        if pair_type == 'same_line_unordered':
            matched = [tuple(sorted(pair)) for pair in matched]
        assert len(matched) == len(set(matched)) <= len(car_pairs)
        counts[pair_type] = (len(car_pairs), tuple(matched))
    return counts


def card_only(record):
    card = {key: value for key, value in record.items() if key not in OUTCOME_KEYS}
    assert input_digest(card) == record['input_sha256']
    return card


def dates(start, stop):
    return (start + timedelta(days=offset) for offset in range((stop - start).days))


def audit(records):
    earliest = START - timedelta(days=max(WINDOWS))
    prior_counts = {pair_type: {} for pair_type in PAIR_TYPES}
    totals = {pair_type: Counter() for pair_type in PAIR_TYPES}
    support = {window: {pair_type: Counter() for pair_type in PAIR_TYPES} for window in WINDOWS}
    daily = {}
    day_rows = {day: [] for day in dates(earliest, END + timedelta(days=1))}
    for record in records:
        day = date.fromisoformat(record['day'])
        if day in day_rows:
            day_rows[day].append(record)
    for day, rows in day_rows.items():
        pairs = [lineup_pairs(card_only(row)) for row in rows]
        if day >= START:
            daily[day.isoformat()] = {'registered': len(rows)}
            for pair_type in PAIR_TYPES:
                pair_rows = [row[pair_type][1] for row in pairs]
                totals[pair_type].update(races_with_pairs=sum(bool(values) for values in pair_rows),
                                         published_pairs=sum(row[pair_type][0] for row in pairs),
                                         identifiable_pairs=sum(map(len, pair_rows)))
                for window in WINDOWS:
                    history = Counter()
                    for prior_day in dates(day - timedelta(days=window), day):
                        history.update(prior_counts[pair_type][prior_day])
                    counts = support[window][pair_type]
                    for repetitions in REPETITIONS:
                        qualifying = [sum(history[pair] >= repetitions for pair in row) for row in pair_rows]
                        counts[f'pairs_at_least_{repetitions}'] += sum(qualifying)
                        counts[f'races_at_least_{repetitions}'] += sum(bool(n) for n in qualifying)
        if day < END:
            for pair_type in PAIR_TYPES:
                # These results enter only after all target support for this day has been counted.
                prior_counts[pair_type][day] = Counter(pair for record, row in zip(rows, pairs, strict=True)
                    if record['result_status'] == 'COMPLETE' for pair in row[pair_type][1])
    for pair_type in PAIR_TYPES:
        total = totals[pair_type]['identifiable_pairs']
        for repetitions in REPETITIONS:
            counts = [support[window][pair_type][f'pairs_at_least_{repetitions}'] for window in WINDOWS]
            assert counts == sorted(counts) and counts[-1] <= total
    return dict(registered_races=sum(day['registered'] for day in daily.values()), days=len(daily),
                missing_source_dates=sum(not rows for rows in day_rows.values()),
                history_starts=earliest.isoformat(), target_start=START.isoformat(), target_end=END.isoformat(),
                same_day_outcome_inputs=0, official_identity_verified=False,
                original_cutoff_authenticated=False, pair_totals=totals, windows=support)


if __name__ == '__main__':
    source = Path(sys.argv[1])
    assert source.name == 'keirin.db'
    records, _ = load_archives([source])
    print(json.dumps(dict(schema='DT_R1_ARCHIVE_PAIR_HISTORY_SUPPORT_V1',
                          archive_sha256=PINNED_SOURCE_SHA256[source.name], **audit(records)),
                     indent=2, sort_keys=True, allow_nan=False))
