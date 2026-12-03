"""Private prior-day DT-R1 inputs from a caller's pinned official SP archive."""
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta
from hashlib import sha256
import json
import re

from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai.keirin_nationwide_cipher_history import GitCipherArchiveError
from race_ai.keirin_official_rider_history import NUMERIC, NON_NUMERIC, _identities

from . import official_inputs
from .admission import _lines, _riders, _source_proof
from .data import input_digest
from .official_phase_source_audit import OfficialPhaseFieldAudit, verified_half_laps
from .policy import check_race_day, checked_sha, clock, digest


POLICY = 'DT_R1_OFFICIAL_PRIOR_7_JST_DAYS_V1'
HALF_LAP_POLICY = 'DT_R1_OFFICIAL_PRIOR_7_JST_DAYS_AGARI_V1'
BACK_POLICY = 'DT_R1_OFFICIAL_PRIOR_7_JST_DAYS_BACK_V1'
BACK_HALF_LAP_POLICY = 'DT_R1_OFFICIAL_PRIOR_7_JST_DAYS_BACK_AGARI_V1'
LOOKBACK_DAYS = 7
EXTENDED_RESEARCH_LOOKBACK_DAYS = 14
_RESEARCH_LOOKBACK_POLICY = 'DT_R1_OFFICIAL_BOUNDED_RESEARCH_LOOKBACK_V1'
_PROJECTIONS = {
    (False, False): (POLICY, 'official-archive-replay'),
    (True, False): (HALF_LAP_POLICY, 'official-archive-half-lap-replay'),
    (False, True): (BACK_POLICY, 'official-archive-back-replay'),
    (True, True): (BACK_HALF_LAP_POLICY, 'official-archive-back-half-lap-replay'),
}


class _HistoryHold(ValueError):
    pass


def _need(ok):
    if not ok:
        raise _HistoryHold('DT_R1_OFFICIAL_HISTORY_UNVERIFIED')


def _project_authenticated(store, meta, revision, private_pem, *, include_back=False):
    original, replay, final_capture = records._replay_saved_result(
        store, meta, revision, private_pem, strict_archive_reads=True)
    final = replay['official_result']
    snapshot = original['snapshot']
    rid = original['race_id']
    cutoff = clock(final['official_cutoff_at'])
    updated, observed, sealed = (clock(t) for t in
                               (final['source_updated_at'], final['observed_at'], revision['observed_at']))
    _need(rid == final['race_id'] == meta['race_id'] == revision['race_id'] and
          original['day_jst'] == store.day and
          final['schema'] == 'RACE_AI_KEIRIN_OFFICIAL_SP_FINAL_ORDER_V1' and
          final['status'] == 'FINAL_NORMAL' and final['refund_status'] == 'NONE' and
          cutoff == clock(snapshot['published_cutoff_at']) == clock(original['baseline']['published_cutoff_at']) and
          cutoff < updated <= observed <= sealed and clock(meta['observed_at']) <= sealed)
    check_race_day(store.day, final['official_cutoff_at'])
    final_sha = checked_sha(final['source_sha256'])
    proof = _source_proof(dict(original, origin_receipts=replay['origin_receipts']), meta, snapshot, rid, store.day)
    field = _identities(snapshot['riders'], 'athlete_id')
    _need(field == _identities(final['starters'], 'registration_id') ==
          _identities(final['finishes'], 'registration_id'))
    finishes = []
    for result in sorted(final['finishes'], key=lambda item: item['car']):
        place, status = result['place'], result['status']
        _need((status in NUMERIC and type(place) is int and 1 <= place <= len(field)) or
              (status in NON_NUMERIC and place is None))
        finishes.append(dict(car=result['car'], rank=place, status=status,
            incident=status != 'FINISHED', cancelled=False, absence=False,
            half_lap_seconds=None, final_lap_seconds=None, sb_mark=None))
    places = Counter(r['rank'] for r in finishes if r['rank'] is not None)
    next_place = 1
    for place, count in sorted(places.items()):
        _need(place == next_place)
        next_place += count
    starter = dict(race_id=rid, source_at=snapshot['cutoff_source']['captured_at'],
                   riders=[dict(number=car, registration=registration) for car, registration in field.items()])
    riders = _riders(snapshot, starter, rid)
    race_class = 'L1' if snapshot.get('competition') == 'GIRLS' else 'UNKNOWN'
    row = dict(race_id=rid, day=store.day, venue_code=rid[8:10], race_class=race_class,
        field_size=len(riders), field_supported=True, riders=riders, cohort='prospective',
        identity_scope=official_inputs.IDENTITY_NAMESPACE,
        cutoff_at=snapshot['published_cutoff_at'], available_at=snapshot['as_of'],
        source_available_at=snapshot['as_of'], source_available_at_verified=True,
        source_verified_at=proof['latest_server_evidence_at'], source_attestation_sha256=proof['evidence_sha256'],
        source_admission_status='ADMITTED', pre_cutoff_authenticated=True,
        source_original_evidence_sha256=meta['evidence_sha256'],
        result_admission_status='ADMITTED', official_result_authenticated=True,
        result_source_observed_at=final['observed_at'], result_at=revision['observed_at'],
        result_source_sha256=final_sha, result_revision_evidence_sha256=revision['evidence_sha256'],
        result_rows=finishes)
    row.update(_lines(snapshot, list(field), race_class))
    if include_back:
        raw = final_capture.get('raw_result') if isinstance(final_capture, dict) else None
        leader = OfficialPhaseFieldAudit().add(raw, final)
        row['official_back_leader_car'] = leader if type(leader) is int and leader in field else None
    row['input_sha256'] = input_digest(row)
    return (row, updated, observed), final_capture, final


def _with_half_laps(projection, final_capture, final):
    if not isinstance(final_capture, dict):
        return projection
    half_laps = verified_half_laps(final_capture.get('raw_result'), final)
    row, updated, observed = projection
    finishes = [dict(result, half_lap_seconds=half_laps.get(result['car'])) for result in row['result_rows']]
    return dict(row, result_rows=finishes), updated, observed


def _project(store, meta, revision, private_pem, *, include_half_lap=False, include_back=False):
    projection, capture, final = _project_authenticated(store, meta, revision, private_pem, include_back=include_back)
    return _with_half_laps(projection, capture, final) if include_half_lap else projection


class ArchiveHistoryCache:
    """Share verified projections between identical archive trees in one replay job."""

    def __init__(self, repo, private_pem):
        self._repo = repo
        self._key_fingerprint = sha256(private_pem).digest()
        self._scopes = {}
        self._form_parents = {}
        self._ancestors = {}
        self._projections = {}

    def for_store(self, store, private_pem, *, policy=POLICY):
        _need(policy in (POLICY, HALF_LAP_POLICY, BACK_POLICY, BACK_HALF_LAP_POLICY))
        if store.repo != self._repo or sha256(private_pem).digest() != self._key_fingerprint:
            return None
        scope = store.head, store.day, policy
        if scope not in self._scopes:
            try:
                self._scopes[scope] = self._matching_projections(store, policy)
            except (ValueError, TypeError, KeyError):
                # An unproven cache identity leaves verification at the original pin.
                self._scopes[scope] = None
        return self._scopes[scope]

    def _matching_projections(self, store, policy):
        baseline = f'{archive.ROOT}/{store.day}'
        folders = (f'{records.ROOT}/{store.day}', baseline)
        _, listing = archive._cmd(self._repo, '--no-replace-objects', 'ls-tree', '--full-tree',
                                  store.head, '--', *folders)
        trees = {}
        for entry in listing.splitlines():
            header, tab, path = entry.partition('\t')
            mode, kind, tree = header.split()
            _need(tab and path in folders and path not in trees and mode == '040000' and
                  kind == 'tree' and archive.COMMIT.fullmatch(tree))
            trees[path] = tree
        if set(trees) != set(folders):
            return None
        identity = tuple(trees[folder] for folder in folders)
        if identity not in self._form_parents:
            self._form_parents[identity] = self._conditioned_parents(store, baseline)
        for parent in self._form_parents[identity]:
            ancestry = (parent, store.head)
            if ancestry not in self._ancestors:
                status, _ = archive._cmd(self._repo, '--no-replace-objects', 'merge-base',
                                          '--is-ancestor', parent, store.head, okay=True)
                self._ancestors[ancestry] = status == 0
            if not self._ancestors[ancestry]:
                return None
        return self._projections.setdefault((identity, policy), {})

    def _conditioned_parents(self, store, baseline):
        _, paths = archive._cmd(self._repo, '--no-replace-objects', 'ls-tree', '-r', '--name-only',
                                store.head, '--', baseline)
        receipts = {archive._form_refs(rid)[1] for rid in store.index['results']}
        parents = set()
        for path in sorted(receipts.intersection(paths.splitlines())):
            receipt = json.loads(archive.read_blob_bytes(self._repo, store.head, path))
            parent = receipt['previous_archive_commit']
            _need(type(parent) is str and archive.COMMIT.fullmatch(parent))
            parents.add(parent)
        return parents


class OfficialHistory:
    """Select only replayed results in the exact archive already read for this job.

    Half-lap and B checkpoint projections are separately pinned research opt-ins.
    """

    def __init__(self, store, private_pem, *, shared_replays=None, include_half_lap=False, include_back=False,
                 preselect_by_verified_roster=False):
        _need(all(type(option) is bool for option in (include_half_lap, include_back, preselect_by_verified_roster)))
        self._include_half_lap = include_half_lap
        self._include_back = include_back
        self._preselect_by_verified_roster = preselect_by_verified_roster
        self._policy, self._verifier = _PROJECTIONS[include_half_lap, include_back]
        _need(isinstance(store.head, str) and re.fullmatch('[0-9a-f]{40}', store.head) is not None)
        self._repo, self._head, self._day = store.repo, store.head, date.fromisoformat(store.day)
        self._private_pem = private_pem
        self._days = {}
        self._verified = {}
        self._rosters = {}
        self._prefetch_attempted = False
        self._shared_replays = shared_replays
        self._paired_half_lap = False

    def for_day(self, store):
        """Share immutable archive replays across targets without sharing their clocks."""
        _need(store.repo == self._repo and store.head == self._head)
        selected = OfficialHistory(store, self._private_pem, shared_replays=self._shared_replays,
                                   include_half_lap=self._include_half_lap, include_back=self._include_back,
                                   preselect_by_verified_roster=self._preselect_by_verified_roster)
        selected._days = self._days
        selected._verified = self._verified
        selected._rosters = self._rosters
        selected._paired_half_lap = self._paired_half_lap
        return selected

    def with_half_lap(self, store):
        """Share authenticated results with the timing projection of the same pinned day."""
        _need(not self._include_half_lap and store.repo == self._repo and store.head == self._head and
              store.day == self._day.isoformat())
        selected = OfficialHistory(store, self._private_pem, shared_replays=self._shared_replays,
                                   include_half_lap=True, include_back=self._include_back,
                                   preselect_by_verified_roster=self._preselect_by_verified_roster)
        selected._days = self._days
        selected._verified = self._verified
        selected._rosters = self._rosters
        self._paired_half_lap = selected._paired_half_lap = True
        return selected

    def _store(self, day):
        if day not in self._days:
            selected = records.RecordStore(self._repo, day, index_commit=self._head, reuse_owner_key=True)
            _need(selected.head == self._head and selected.day == day)
            self._days[day] = selected
        return self._days[day]

    def _cache_key(self, store, original, revision, *, policy=None):
        return policy or self._policy, store.day, original['evidence_sha256'], revision['evidence_sha256']

    def _load_projection(self, store, original, revision):
        if not self._paired_half_lap:
            return _project(store, original, revision, self._private_pem,
                            include_half_lap=self._include_half_lap, include_back=self._include_back)
        baseline, capture, final = _project_authenticated(store, original, revision, self._private_pem,
                                                         include_back=self._include_back)
        try:
            timed = _with_half_laps(baseline, capture, final)
        except Exception:
            # An optional timing parser failure cannot withhold an authenticated baseline.
            timed = None
        if self._include_half_lap:
            own_projection, other_projection = timed, baseline
        else:
            own_projection, other_projection = baseline, timed
        other_policy = _PROJECTIONS[not self._include_half_lap, self._include_back][0]
        other_key = self._cache_key(store, original, revision, policy=other_policy)
        self._verified[other_key] = other_projection
        return own_projection

    def _latest(self, store, original, versions, at):
        # A future correction is invisible at this clock, even if the pinned
        # commit contains it. Invalid eligible revisions hold the entire race.
        previous_clock, previous = None, None
        for revision in versions:
            sealed = clock(revision['observed_at'])
            if sealed > at:
                continue
            _need(previous_clock is None or previous_clock < sealed)
            previous_clock = sealed
            key = self._cache_key(store, original, revision)
            if key not in self._verified:
                shared = (self._shared_replays.for_store(store, self._private_pem, policy=self._policy)
                          if self._shared_replays is not None else None)
                shared_key = digest(dict(original=original, revision=revision)) if shared is not None else None
                if shared is not None and shared_key in shared:
                    self._verified[key] = shared[shared_key]
                else:
                    try:
                        self._verified[key] = self._load_projection(store, original, revision)
                    except GitCipherArchiveError:
                        # A failed archive read must not produce a smaller forecast history.
                        raise
                    except (ValueError, KeyError, TypeError, OverflowError):
                        self._verified[key] = None
                    else:
                        if shared is not None and self._verified[key] is not None:
                            shared[shared_key] = self._verified[key]
            _need(self._verified[key] is not None)
            row, updated, observed = self._verified[key]
            _need(clock(row['result_at']) == sealed and clock(row['source_verified_at']) <= at)
            if previous is not None:
                prior, prior_updated, prior_observed = previous
                _need(prior_updated <= updated and prior_observed <= observed)
                revised_source = prior_updated < updated and prior['result_source_sha256'] != row['result_source_sha256']
                if prior['result_rows'] != row['result_rows'] and not revised_source:
                    _need(self._include_half_lap)
                    # An unadvanced timing-only change cannot replace already authenticated finishes.
                    finishes = [dict(item, half_lap_seconds=None) for item in row['result_rows']]
                    _need([dict(item, half_lap_seconds=None) for item in prior['result_rows']] == finishes)
                    row = dict(row, result_rows=finishes)
                if (self._include_back and not revised_source and
                        prior['official_back_leader_car'] != row['official_back_leader_car']):
                    # A newly sealed copy without an official revision cannot
                    # replace checkpoint evidence while the finish stays valid.
                    row = dict(row, official_back_leader_car=None)
            previous = row, updated, observed
        return previous[0] if previous is not None else None

    def _prefetch(self, priors, at):
        paths, folders = set(), set()
        for store, original, versions in priors:
            available = [revision for revision in versions if clock(revision['observed_at']) <= at and
                         self._cache_key(store, original, revision) not in self._verified]
            if not available:
                continue
            rid = original['race_id']
            folder = f'{records.ROOT}/{store.day}'
            folders.update((folder, f'{archive.ROOT}/{store.day}'))
            paths.update(archive._refs(rid))
            paths.update(archive._form_refs(rid))
            paths.update(f"{folder}/{meta['evidence_sha256']}.sealed.json" for meta in (original, *available))
        self._warm(paths, folders)

    def _warm(self, paths, folders):
        if not paths:
            return
        try:
            archive.prefetch_pinned_blobs(self._repo, self._head, paths, sorted(folders))
        except GitCipherArchiveError:
            # Warming the cache cannot change which authenticated records are required.
            # Verification below still fails closed on actual read errors.
            pass

    def _roster(self, store, original):
        key = store.day, original['evidence_sha256']
        if key not in self._rosters:
            try:
                snapshot = store.read(original, self._private_pem)['snapshot']
                _need(snapshot['race_id'] == original['race_id'] and
                      clock(snapshot['published_cutoff_at']) == clock(original['cutoff_at']))
                self._rosters[key] = frozenset(_identities(snapshot['riders'], 'athlete_id').values())
            except GitCipherArchiveError:
                return None
            except (ValueError, KeyError, TypeError, OverflowError):
                self._rosters[key] = None
        return self._rosters[key]

    def _select_priors(self, priors, at, identities):
        eligible = [(store, original, versions) for store, original, versions in priors
                    if any(clock(revision['observed_at']) <= at for revision in versions)]
        paths, folders = set(), set()
        for store, original, _ in eligible:
            if (store.day, original['evidence_sha256']) not in self._rosters:
                folder = f'{records.ROOT}/{store.day}'
                folders.add(folder)
                paths.add(f"{folder}/{original['evidence_sha256']}.sealed.json")
        self._warm(paths, folders)
        selected = []
        for store, original, versions in eligible:
            # A replay can only emit identities from this sealed original's roster.
            # Unknown rosters still go through the complete authoritative replay.
            roster = self._roster(store, original)
            if roster is None or not identities.isdisjoint(roster):
                selected.append((store, original, versions))
        return selected

    def arguments(self, payload, original, prediction_at):
        """Return kwargs for official_inputs.prepare scoped to this exact target."""
        target = official_inputs.verification_payload(
            payload, original, prediction_at=prediction_at)['normalized_input']
        return self._arguments_for_target(target, prediction_at)

    def _arguments_for_target(self, target, prediction_at, *, lookback_days=LOOKBACK_DAYS):
        _need(type(lookback_days) is int and lookback_days in (LOOKBACK_DAYS, EXTENDED_RESEARCH_LOOKBACK_DAYS))
        extended = lookback_days == EXTENDED_RESEARCH_LOOKBACK_DAYS
        _need(target['day'] == self._day.isoformat())
        at = clock(prediction_at)
        identities = {r['official_registration_id'] for r in target['riders']}
        history = []
        stores = [self._store((self._day - timedelta(days=days)).isoformat())
                  for days in range(lookback_days, 0, -1)]
        priors = [(store, store.index['originals'][rid], versions) for store in stores
                  for rid, versions in sorted(store.index['results'].items())]
        if self._preselect_by_verified_roster:
            priors = self._select_priors(priors, at, identities)
            self._prefetch(priors, at)
        elif extended or not self._prefetch_attempted:
            self._prefetch(priors, at)
            if not extended:
                self._prefetch_attempted = True
        for store, original, versions in priors:
            try:
                row = self._latest(store, original, versions, at)
            except _HistoryHold:
                continue
            if row and any(r['official_registration_id'] in identities for r in row['riders']):
                history.append(row)
        expected = digest(dict(schema=official_inputs.HISTORY_SCHEMA, prediction_at=prediction_at,
            target_race_id=target['race_id'], target_input_sha256=target['input_sha256'],
            identity_namespace=official_inputs.IDENTITY_NAMESPACE, history_records=history))
        receipt_binding = dict(policy=self._policy, archive_commit=self._head, payload_sha256=expected)
        if extended:
            receipt_binding.update(selection_policy=_RESEARCH_LOOKBACK_POLICY, lookback_days=lookback_days)
        receipt = digest(receipt_binding)

        def verify(packet):
            _need(digest(packet) == expected)
            return dict(verified=True, independent=True, verifier=self._verifier,
                        payload_sha256=expected, receipt_sha256=receipt)

        return dict(history_records=deepcopy(history), history_verifier=verify)
