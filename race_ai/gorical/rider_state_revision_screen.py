"""Screen authenticated official result revisions before replaying any GORICAL forecasts."""

from datetime import datetime, time, timedelta
from pathlib import Path
from secrets import token_hex

from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError
from race_ai.keirin_official_nationwide_records import RecordStore
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, OfficialHistory
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .freeze import _git_pin, _utc
from .official import official_model_history_record
from .replay import JST


PUBLIC_SCHEMA = 'GORICAL_RIDER_STATE_REVISION_SCREEN_V1'
MAX_PAIRS = 12
MAX_VERSIONS = 24
_ERRORS = (GitCipherArchiveError, KeyError, OSError, OverflowError, TypeError, ValueError)


def _candidates(reader, day, boundary):
    for offset in range(LOOKBACK_DAYS, 0, -1):
        prior_day = (day - timedelta(days=offset)).isoformat()
        store = reader._store(prior_day)
        for race, versions in sorted(store.index['results'].items()):
            visible = tuple((version, observed) for version in versions
                            if (observed := clock(version['observed_at'])) < boundary)
            if len(visible) >= 2:
                chain, clocks = zip(*visible)
                ordered = all(earlier < later for earlier, later in zip(clocks, clocks[1:]))
                yield store, store.index['originals'][race], chain, ordered


def _projection(reader, store, original, prefix, boundary):
    version = prefix[-1]
    at = clock(version['observed_at'])
    race = original['race_id']
    row = reader._latest(store, original, prefix, at)
    if (row is None or row['day'] != store.day or row['race_id'] != race or version['race_id'] != race
            or checked_sha(row['source_original_evidence_sha256']) != original['evidence_sha256']
            or checked_sha(row['result_revision_evidence_sha256']) != version['evidence_sha256']
            or clock(row['result_at']) != at):
        raise ValueError('GORICAL_RIDER_STATE_REVISION_SCREEN_BINDING')
    model_input = official_model_history_record(row, boundary.isoformat())
    return None if model_input is None else {key: value for key, value in model_input.items() if key != 'available_at'}


def _screen_chain(reader, store, original, versions, ordered, boundary):
    facts = []
    # _latest checks each eligible prefix with the official source chronology
    # rules and shares immutable projections across prefixes in its cache.
    for stop in range(1, len(versions) + 1):
        projectable = False
        model_facts = None
        if ordered:
            try:
                model_facts = _projection(reader, store, original, versions[:stop], boundary)
                projectable = True
            except _ERRORS:
                pass
        facts.append((projectable, model_facts))
    for pos, (before, after) in enumerate(zip(versions, versions[1:])):
        old_ok, old = facts[pos]
        new_ok, new = facts[pos + 1]
        row = dict(race_id=original['race_id'], result_day_jst=store.day,
                   official_original_sha256=original['evidence_sha256'],
                   previous_revision_sha256=before['evidence_sha256'],
                   forecast_revision_sha256=after['evidence_sha256'],
                   previous_result_available_at=before['observed_at'],
                   forecast_result_available_at=after['observed_at'])
        if not old_ok or not new_ok:
            row['classification'] = 'held'
        elif old is None and new is None:
            row['classification'] = 'both_model_ineligible'
        elif old == new:
            row['classification'] = 'equivalent'
        else:
            row['classification'] = 'meaning_changed'
            row['history_rider_ids'] = sorted({entrant['rider_id'] for projection in (old, new)
                                             if projection is not None for entrant in projection['entrants']})
        yield row


def screen_rider_state_revisions(repo, day, index, private_pem, *, at):
    """Compare adjacent official versions as of the reported screening boundary.

    A separate frozen-forecast audit checks availability at each original input clock.
    """
    repo, index, at = Path(repo), _git_pin(index), _utc(at)
    target_day = checked_day(day)
    if not private_pem or target_day > at.astimezone(JST).date():
        raise ValueError('GORICAL_RIDER_STATE_REVISION_SCREEN_SCOPE')
    end_of_day = datetime.combine(target_day + timedelta(days=1), time.min, tzinfo=JST)
    boundary = min(at, end_of_day)
    store = RecordStore(repo, day, index_commit=index, reuse_owner_key=True)
    if store.head != index or store.day != day:
        raise ValueError('GORICAL_RIDER_STATE_REVISION_SCREEN_ARCHIVE')
    reader = OfficialHistory(store, private_pem, include_back=True)
    candidates = tuple(_candidates(reader, target_day, boundary))
    versions = sum(len(chain) for _, _, chain, _ in candidates)
    pairs = versions - len(candidates)
    counts = dict(candidate_pairs=pairs, candidate_versions=versions, verified_pairs=0,
                  meaning_changed=0, equivalent=0, both_model_ineligible=0, held=0)
    records = []
    if pairs > MAX_PAIRS or versions > MAX_VERSIONS:
        counts['held'] = pairs
        state = 'HELD_REVISION_COVERAGE'
    elif not candidates:
        state = 'NO_ELIGIBLE_REVISION_PAIRS'
    else:
        reader._prefetch([(day_store, original, chain) for day_store, original, chain, ordered in candidates
                          if ordered], boundary)
        for day_store, original, chain, ordered in candidates:
            for row in _screen_chain(reader, day_store, original, chain, ordered, boundary):
                counts[row['classification']] += 1
                records.append(row)
        counts['verified_pairs'] = pairs - counts['held']
        if counts['held']:
            state = 'HELD_REVISION_COVERAGE'
        elif counts['meaning_changed']:
            state = 'MATERIAL_REVISIONS_FOUND'
        else:
            state = 'NO_MATERIAL_REVISIONS'
    # These classifications may be guessable from public index metadata.
    # A private nonce prevents the public digest from identifying individual pairs.
    details = dict(records=records, binding_nonce=token_hex(16))
    public = dict(schema=PUBLIC_SCHEMA, day_jst=day, archive_commit=index, state=state,
                  revision_cutoff_at=boundary.isoformat(), counts=counts, details_sha256=digest(details))
    return public, details
