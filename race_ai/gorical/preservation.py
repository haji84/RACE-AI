"""Cutoff-based aggregate coverage on the existing protected daily ledger."""

from collections import Counter

from race_ai import keirin_official_nationwide_records as official
from research.chatgpt_dt_r1.policy import check_race_day, clock, digest

from .freeze import _slot
from .official import T15
from .shadow_archive import frozen_slots


_HOLDS = (KeyError, OSError, TypeError, ValueError)
_COUNTS = (
    'registered_races', 'official_originals_outside_registry', 'registered_without_official_original',
    'official_original_after_as_of', 'official_cutoff_invalid', 'known_cutoff_races', 'unknown_cutoff_races',
    'official_original_indexed_after_t15', 'official_cutoff_due', 't15_due_races', 't15_due_preserved',
    't15_due_missing', 't15_due_unverified_or_mismatched', 't15_due_conflicting',
    'before_t15_races', 'before_t15_preserved', 'before_t15_pending',
)


def _coverage_at(store, private_pem, evidence, at, counts):
    registry_meta = store.index['registry']
    if registry_meta is None:
        return 'HELD_OFFICIAL_REGISTRY_MISSING', None
    try:
        if clock(registry_meta['observed_at']) > at:
            return 'HELD_OFFICIAL_REGISTRY_AFTER_AS_OF', None
        registry = official.replay_registry(store.read(registry_meta, private_pem))
        registered = set(registry['registered_race_ids'])
        complete = registry['day_inventory_complete']
        if len(registered) != len(registry['registered_race_ids']) or type(complete) is not bool:
            raise ValueError('GORICAL_PRESERVATION_REGISTRY')
    except _HOLDS:
        return 'HELD_OFFICIAL_REGISTRY_UNVERIFIED', None

    originals = store.index['originals']
    counts['registered_races'] = len(registered)
    counts['official_originals_outside_registry'] = len(originals.keys() - registered)
    pending = []
    for race_id in registered:
        original = originals.get(race_id)
        if original is None:
            counts['registered_without_official_original'] += 1
            continue
        try:
            check_race_day(store.day, original['cutoff_at'])
            cutoff, indexed_at = clock(original['cutoff_at']), clock(original['observed_at'])
            if original['race_id'] != race_id:
                raise ValueError('GORICAL_PRESERVATION_SOURCE')
        except _HOLDS:
            counts['official_cutoff_invalid'] += 1
            continue
        if indexed_at > at:
            counts['official_original_after_as_of'] += 1
            continue
        deadline = cutoff - T15
        counts['known_cutoff_races'] += 1
        counts['official_original_indexed_after_t15'] += indexed_at > deadline
        counts['official_cutoff_due'] += cutoff <= at
        slot = _slot(store.day, race_id)
        item = evidence.get(slot)
        try:
            preserved = (item is not None and item[0] == race_id and clock(item[1]) == cutoff
                         and item[2] == digest(original) and indexed_at <= clock(item[3]) <= min(at, deadline))
        except _HOLDS:
            preserved = False
        if deadline > at:
            counts['before_t15_races'] += 1
            counts['before_t15_preserved'] += preserved
            counts['before_t15_pending'] += not preserved
        elif preserved:
            counts['t15_due_preserved'] += 1
        else:
            pending.append(slot)
    counts['unknown_cutoff_races'] = len(registered) - counts['known_cutoff_races']
    counts['t15_due_races'] = counts['known_cutoff_races'] - counts['before_t15_races']
    if not counts['t15_due_races']:
        state = 'HELD_NO_T15_DUE_RACES' if counts['known_cutoff_races'] else 'HELD_NO_KNOWN_OFFICIAL_CUTOFFS'
        return state, complete

    try:
        archived = frozen_slots(store.repo, store.head, store.day) if pending else set()
    except _HOLDS:
        return 'HELD_P1_ARCHIVE_CARDINALITY', complete
    for slot in pending:
        if slot in archived or slot in evidence:
            counts['t15_due_unverified_or_mismatched'] += 1
            counts['t15_due_conflicting'] += slot in evidence and evidence[slot] is None
        else:
            counts['t15_due_missing'] += 1
    return 'T15_COVERAGE_MEASURED', complete


def summarize_preservation(store, private_pem, evidence, *, at, evaluation_sha256):
    """Report the observed subset whose official archived cutoff is known and due."""
    counts = Counter(dict.fromkeys(_COUNTS, 0))
    state, complete = _coverage_at(store, private_pem, evidence, at, counts)
    rate = counts['t15_due_preserved'] / counts['t15_due_races'] if state == 'T15_COVERAGE_MEASURED' else None
    report = dict(schema='GORICAL_FORECAST_PRESERVATION_COVERAGE_V1', day_jst=store.day,
                  official_index_commit=store.head, observed_at=at.isoformat(), state=state,
                  scope='REGISTERED_RACES_WITH_ARCHIVED_OFFICIAL_CUTOFF_DUE_AT_T15', registry_complete=complete,
                  scoring_evaluation_sha256=evaluation_sha256, counts=dict(counts), preservation_rate_among_t15_due=rate)
    return dict(report, evidence_sha256=digest(report))
