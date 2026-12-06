"""Official settlement intake for the existing KEIRIN confidence job."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
import re
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from race_ai import keirin_nationwide_auto_generator as model
from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai import keirin_official_paired_measurement as measured
from race_ai import keirin_public_forecasts as public
from race_ai import keirin_whole_shortlist_confidence as confidence
from race_ai.gorical import site_feed, weather_archive
from race_ai.keirin_nationwide_forecast_view import JST
from scripts import keirin_publish_shortlist_confidence as previous

# Leave time for the protected Git write and verify the actual remote
# readback before exposing any confidence receipt.
_WRITE_WINDOW = timedelta(minutes=2)
_HISTORY_RACES_PER_DAY = 24
_BASELINE = {'a': model.MODEL_A, 'b': model.MODEL_B}
_RETRY = {'KEIRIN_NOTE_FEED_CONCURRENT_UPDATE', 'KEIRIN_NOTE_FEED_REMOTE_READBACK'}


def _path(day, *, locked=False):
    prefix = 'race-confidence-frozen' if locked else 'race-confidence'
    return f'measurements/{prefix}-{day}.json'


def _audit_path(day):
    return f'measurements/race-confidence-accuracy-{day}.json'


def _official_revision(arm):
    return model.digest({'baseline_model': _BASELINE[arm]})


def _offers(store, head, day, coverage):
    for row in previous._selections(store, head, day, coverage):
        policy, arm, market, _, revision = row.series
        if market != '3t':
            continue
        if policy in ('official', 'official-market'):
            revision = _official_revision(arm)
        variant = f'racecard-{arm}' if policy == 'racecard-forecasts' and arm in _BASELINE else arm
        selection = confidence.Selection(row.race_id, variant, policy, revision,
                                         row.selected_at, row.cutoff, row.tickets)
        yield selection, row.available, row.starters
    raw = store.read_previous(head, f'gorical/{day}.json')
    if not raw:
        return
    try:
        packet = site_feed.checked(public._json(raw))
        public.need(packet['day'] == day, 'CONFIDENCE_PREDICTION_DAY')
    except (ValueError, KeyError, TypeError):
        coverage['gorical_forecast_held'] += 1
        return
    for row in packet['races']:
        selection = confidence.Selection(row['race_id'], 'gorical', 'gorical-verified-shortlist', '',
                                         row['verified_at'], row['cutoff_at'],
                                         [tuple(map(int, ticket.split('-'))) for ticket in row['trifecta']])
        yield selection, row['verified_at'], ()


def _read_frozen(store, head, day, *, locked=False):
    raw = store.read_previous(head, _path(day, locked=locked))
    if not raw:
        return []
    data = public._json(raw)
    public.need(data['schema'] == confidence.SCHEMA and data['day'] == day, 'CONFIDENCE_RECEIPT_SCHEMA')
    rows = confidence.append_frozen([], data['rows'])
    public.need(len(rows) == len(data['rows']), 'CONFIDENCE_RECEIPT_ROWS')
    for row in rows:
        deadline = min(model.when(row['cutoff_at']), model.when(row['deadline_at']))
        frozen = model.when(row['frozen_at'])
        public.need(row['race_id'].startswith(day.replace('-', '')) and frozen < deadline,
                    'CONFIDENCE_RECEIPT_CUTOFF')
        if not locked:
            public.need(frozen <= model.when(row['verified_at']) < deadline and
                        archive.COMMIT.fullmatch(row['lock_commit']), 'CONFIDENCE_RECEIPT_UNWITNESSED')
    return rows


def _baseline_matches(selection, original):
    arm = selection.model
    source = original['baseline'][arm.upper()]
    ordered = tuple(tuple(ticket) for ticket in source['ranked_tickets'])
    return (source['model'] == _BASELINE[arm] and selection.revision == _official_revision(arm) and
            selection.tickets == ordered[:len(selection.tickets)] and
            (model.when(original['baseline_sealed_at']) <= model.when(selection.selected_at)
             if selection.policy == 'official-market'
             else model.when(original['baseline_sealed_at']) == model.when(selection.selected_at)))


def _weather_records(reader, pin, private, race_ids, coverage):
    """Reuse only independently replayed weather approved for forecast use."""
    by_day = defaultdict(set)
    for race_id in race_ids:
        by_day[datetime.strptime(race_id[:8], '%Y%m%d').date().isoformat()].add(race_id)
    conditions = defaultdict(list)
    for day, ids in by_day.items():
        folder = f'{weather_archive.PREFIX}/{day}/'
        _, paths = archive._cmd(reader, 'ls-tree', '-r', '--name-only', pin, '--', folder)
        for path in paths.splitlines():
            match = re.fullmatch(re.escape(folder) + r'([1-9][0-9]{0,17})\.receipt\.json', path)
            if match is None:
                continue
            try:
                raw = archive.read_blob_bytes(reader, pin, path, max_bytes=4096)
                source = public._json(raw)
                if source['race_id'] not in ids:
                    continue
                proof = weather_archive._read_at(reader, pin, day, match[1], private)
                if proof and proof.get('forecast_admitted') is True:
                    conditions[source['race_id']].append(proof)
                else:
                    coverage['weather_not_admitted'] += 1
            except (ValueError, TypeError, KeyError, OSError, TimeoutExpired):
                coverage['weather_replay_held'] += 1
    return conditions


def _weather_asof(selection, proofs, original_sha):
    candidates = [
        (model.when(proof['readback_completed_at']), proof['observation']['rain_1h_mm'])
        for proof in proofs
        if original_sha and proof['race']['original_sha256'] == original_sha
        and model.when(proof['observation']['observed_at']) <= model.when(proof['readback_completed_at'])
        <= model.when(selection.selected_at)
    ]
    if not candidates:
        return None
    return 'RAIN' if max(candidates)[1] > 0 else 'DRY'


def _context(selection, original, cars, weather=None):
    snapshot = original['snapshot'] if original else None
    if snapshot and (model.when(snapshot['as_of']) > model.when(selection.selected_at) or
                     {row['car'] for row in snapshot['riders']} != set(cars)):
        snapshot = None
    return confidence.race_context(selection, snapshot=snapshot, starters=cars, weather=weather)


def _score_day(store, private, end, candidates, coverage, weather=None):
    for rid, offers in sorted(candidates.items()):
        result_meta = previous._prior_revision(store.index['results'].get(rid, ()), end)
        if result_meta is None:
            coverage['pending_official_result'] += len(offers)
            continue
        try:
            original_meta = store.index['originals'][rid]
            original, scored, _ = records._replay_saved_result(store, original_meta, result_meta, private)
            final = measured._result_measurements(original, scored)
            if final is None:
                coverage['void_or_refund'] += len(offers)
                continue
            cutoff, _, winners, _, _ = final
            cars = tuple(rider['car'] for rider in original['snapshot']['riders'])
            result_at = max(model.when(scored['official_result']['observed_at']),
                            model.when(result_meta['observed_at']))
            for selection, bound_at, known_cars in offers:
                deadline = min(cutoff, model.when(selection.cutoff_at))
                if not (model.when(selection.selected_at) <= model.when(bound_at) < deadline < result_at < end
                        and cutoff < result_at and (not known_cars or set(cars) == set(known_cars))
                        and all(set(ticket) <= set(cars) for ticket in selection.tickets)):
                    coverage['settlement_binding_held'] += 1
                    continue
                baseline = selection.policy in ('official', 'official-market')
                if baseline and not _baseline_matches(selection, original):
                    coverage['original_mismatch'] += 1
                    continue
                # The two archived baselines share an exact, timestamped fact
                # snapshot. Other public models require their own common proof.
                frame = (model.digest({'facts': original['baseline']['source_facts_sha256'],
                                       'info_at': selection.selected_at}) if baseline else '')
                known_weather = _weather_asof(selection, (weather or {}).get(rid, ()),
                                              original_meta.get('evidence_sha256'))
                yield confidence.Observation(selection, _context(selection, original, cars, known_weather),
                                             result_at.isoformat(), tuple(winners), frame)
        except (ValueError, TypeError, KeyError, OSError, TimeoutExpired):
            coverage['official_replay_held'] += len(offers)


def _original_publication(store, head, day, selected):
    """Find the first preserved publication of this exact baseline slate."""
    waiting = {(selection.race_id, selection.model): selection for selection in selected}
    if not waiting:
        return
    path = f'forecasts/{day}.json'
    history = store.run(['--no-replace-objects', 'log', '--reverse', '--format=%H %cI', head, '--', path])
    for line in history.decode().splitlines():
        commit, committed = line.split()
        raw = store.read_previous(commit, path)
        if raw is None:
            continue
        packet = public.checked(public._json(raw))
        for row in packet['races']:
            if row['status'] != 'saved':
                continue
            for arm in _BASELINE:
                key = row['race_id'], arm
                selection = waiting.get(key)
                if not selection:
                    continue
                if (model.when(row['saved_at']) != model.when(selection.selected_at) or
                        model.when(row['cutoff_at']) != model.when(selection.cutoff_at) or
                        tuple(map(tuple, row[arm])) != selection.tickets):
                    continue
                arrived = max(committed, packet['published_at'], row['saved_at'], key=model.when)
                if model.when(arrived) < model.when(selection.cutoff_at):
                    yield selection, arrived
                del waiting[key]
        if not waiting:
            break


def _day_candidates(store, head, day, coverage, *, historical):
    frozen = _read_frozen(store, head, day)
    grouped = defaultdict(list)
    seen = set()
    for row in frozen:
        selection = confidence.from_frozen(row)
        grouped[selection.race_id].append((selection, row['verified_at'], ()))
        seen.add(selection.identity)
    if historical:
        unconfirmed = []
        for selection, available, cars in _offers(store, head, day, coverage):
            # Bootstrap the reproducible ordinary publications against
            # the protected original. Adaptive market selections and other
            # policies enter calibration through their witnessed V2 rows.
            if selection.policy != 'official' or selection.identity in seen:
                continue
            seen.add(selection.identity)
            if model.when(available) < model.when(selection.cutoff_at):
                grouped[selection.race_id].append((selection, available, cars))
            else:
                unconfirmed.append(selection)
        for selection, available in _original_publication(store, head, day, unconfirmed):
            grouped[selection.race_id].append((selection, available, ()))
    return frozen, grouped


def _history_scope(offers):
    # Make the runner budget independent of finishing order, venue order
    # and whether a forecast hit. A selected race contributes every model.
    races = sorted(offers, key=lambda rid: model.digest({'race_id': rid, 'scope': confidence.SCHEMA}))
    return {rid: offers[rid] for rid in races[:_HISTORY_RACES_PER_DAY]}


def _deadline(selection, metadata):
    cutoff = model.when(selection.cutoff_at)
    return min(cutoff, model.when(metadata['cutoff_at'])) if metadata else cutoff


def _read_archive(root, private, forecast_store, parent, day, now, clock, progress, coverage, *, skip_current):
    today_rows = _read_frozen(forecast_store, parent, day)
    saved = {confidence.from_frozen(row).identity for row in today_rows}
    locked = _read_frozen(forecast_store, parent, day, locked=True)
    locked_keys = {confidence.from_frozen(row).identity for row in locked}
    awaiting_readback = any(confidence.from_frozen(row).identity not in saved and
                            now < model.when(row['deadline_at']) for row in locked)
    upcoming = [offer for offer in _offers(forecast_store, parent, day, coverage)
                if offer[0].identity not in locked_keys and model.when(offer[1]) <= now and
                now + _WRITE_WINDOW < model.when(offer[0].cutoff_at)]
    target = date.fromisoformat(day)
    historical = [(target - timedelta(days=n)).isoformat() for n in range(10, -1, -1)]
    audit_days = {day, (target - timedelta(days=1)).isoformat()}
    issued, candidates, fit_races, audit_races = {}, {}, set(), {}
    for date_key in historical:
        if not upcoming and date_key not in audit_days:
            continue
        frozen, offers = _day_candidates(
            forecast_store, parent, date_key, coverage, historical=bool(upcoming and date_key != day))
        if date_key in audit_days:
            issued[date_key] = frozen
        sample = _history_scope(offers) if upcoming and date_key != day else {}
        if date_key != day:
            coverage['training_frame_races'] += len(offers)
            coverage['training_selected_races'] += len(sample)
        fit_races.update(sample)
        audited = audit_races[date_key] = {row['race_id'] for row in issued.get(date_key, ())}
        selected = {rid: choices for rid, choices in offers.items() if rid in sample or rid in audited}
        if selected:
            candidates[date_key] = selected
    available_series = {choice.series for scope in candidates.values() for rid, entries in scope.items()
                        if rid in fit_races for choice, _, _ in entries}
    progress('official_archive_head')
    with TemporaryDirectory(prefix='whole-shortlist-archive-', dir=root) as folder:
        reader = Path(folder)
        archive._cmd(reader, 'init', '--quiet', '--template=')
        archive._cmd(reader, 'remote', 'add', 'origin', f'https://github.com/{archive.REPO}.git')
        archive._cmd(reader, 'config', '--local', 'remote.origin.promisor', 'true')
        archive._cmd(reader, 'config', '--local', 'remote.origin.partialclonefilter', 'blob:none')
        pin = records.fetch_partial_head(reader, with_ancestry=True)
        if skip_current and not upcoming and not awaiting_readback:
            expected_audits = [forecast_store.read_previous(parent, _audit_path(date_key))
                               for date_key, rows in issued.items() if rows]
            if all(raw and public._json(raw).get('official_archive_commit') == pin for raw in expected_audits):
                return None
        archive_days = set(records.discover_days_at(reader, pin))
        target_store = (records.RecordStore(reader, day, index_commit=pin, reuse_owner_key=True)
                        if day in archive_days else None)
        eligible, early = [], {}
        for selection, _, cars in upcoming:
            metadata = target_store.index['originals'].get(selection.race_id) if target_store else None
            deadline = _deadline(selection, metadata)
            if now + _WRITE_WINDOW >= deadline:
                continue
            if not selection.revision or selection.series not in available_series:
                reason = 'MODEL_PROVENANCE' if not selection.revision else 'INSUFFICIENT'
                early.setdefault(selection.identity, (selection, deadline, confidence.hold(reason)))
            else:
                eligible.append((selection, cars, metadata, deadline))
        progress('freeze_unsupported_shortlists')
        initial = _publish_frozen(forecast_store, day, pin, parent, early, clock)
        if not eligible:
            candidates = {date_key: {rid: choices for rid, choices in scope.items()
                                    if rid in audit_races[date_key]}
                          for date_key, scope in candidates.items() if date_key in audit_days}
        stores = [(records.RecordStore(reader, date_key, index_commit=pin, reuse_owner_key=True), now)
                  for date_key in reversed(candidates) if date_key in archive_days and candidates[date_key]]
        progress('official_archive_prefetch')
        previous._prefetch(reader, pin, stores, candidates)
        weather_ids = {rid for scope in candidates.values() for rid in scope}
        weather_ids.update(selection.race_id for selection, _, _, _ in eligible)
        weather = _weather_records(reader, pin, private, weather_ids, coverage)
        progress('official_replay')

        def replay(store, end):
            counts = Counter()
            return list(_score_day(store, private, end, candidates[store.day], counts, weather)), counts

        observations = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(replay, store, end) for store, end in stores]
            for job in jobs:
                observed, counts = job.result()
                observations.extend(observed)
                coverage.update(counts)
        progress('whole_shortlist_fit')
        fitted = confidence.fit((obs for obs in observations if obs.selection.race_id in fit_races), day=day)
        targets = {}
        originals = {}
        for selection, cars, metadata, deadline in eligible:
            if clock() + _WRITE_WINDOW >= deadline:
                continue
            original = None
            if metadata:
                if fitted.get((selection.series, False)) is not None:
                    rid = selection.race_id
                    if rid not in originals:
                        try:
                            payload = target_store.read(metadata, private)
                            raw, adjusted = records.archived_original(target_store, payload)
                            originals[rid] = records.replay_original(
                                payload=payload, raw_baseline=raw, raw_conditioned=adjusted, owner_private_pem=private)
                        except (ValueError, TypeError, KeyError, OSError, TimeoutExpired):
                            originals[rid] = None
                    original = originals[rid]
                    if original:
                        bound_cars = tuple(rider['car'] for rider in original['snapshot']['riders'])
                        if cars and set(cars) != set(bound_cars):
                            original = None
                        else:
                            cars = bound_cars
            # The official public projection is emitted from an independently
            # admitted original. Require exact readback of its archived slate.
            authorized = original and (selection.policy not in ('official', 'official-market') or
                                       _baseline_matches(selection, original))
            known_weather = _weather_asof(selection, weather.get(selection.race_id, ()),
                                          metadata.get('evidence_sha256') if metadata else None)
            rating = (confidence.assess(selection, _context(selection, original, cars, known_weather), fitted)
                      if authorized else confidence.hold('INSUFFICIENT' if selection.revision else 'MODEL_PROVENANCE'))
            targets.setdefault(selection.identity, (selection, deadline, rating))
    return pin, issued, observations, targets, initial


def _append_document(store, day, pin, source, additions, *, locked):
    path = _path(day, locked=locked)
    for attempt in range(2):
        parent = store.head()
        store.fetch(parent)
        prior = _read_frozen(store, parent, day, locked=locked)
        rows = confidence.append_frozen(prior, additions)
        if rows == prior:
            return parent, 0
        body = dict(schema=confidence.SCHEMA, day=day, rows=rows, source_commit=source, official_archive_commit=pin)
        commit, raw = public._commit_projection(store, parent, path, body)
        try:
            public._push_projection(store, parent, path, commit, raw)
        except ValueError as error:
            if attempt or str(error) not in _RETRY:
                raise
            next_head = store.head()
            public.need(next_head and next_head != parent, 'CONFIDENCE_CAS')
            store.fetch(next_head)
            store.run(['merge-base', '--is-ancestor', parent, next_head])
            retained = _read_frozen(store, next_head, day, locked=locked)
            public.need(confidence.append_frozen(retained, prior) == retained and
                        confidence.append_frozen(prior, retained) == retained, 'CONFIDENCE_HISTORY_CHANGED')
            continue
        return commit, len(rows)-len(prior)
    raise AssertionError('unreachable')


def _publish_frozen(store, day, pin, source, targets, clock):
    at = clock()
    additions = [dict(confidence.freeze_row(selection, rating, at.isoformat()),
                      deadline_at=deadline.isoformat(), source_commit=source, official_archive_commit=pin)
                 for selection, deadline, rating in targets.values() if at + _WRITE_WINDOW < deadline]
    if additions:
        _append_document(store, day, pin, source, additions, locked=True)
    remote = store.head()
    store.fetch(remote)
    locked = _read_frozen(store, remote, day, locked=True)
    prior = _read_frozen(store, remote, day)
    at = clock()
    known = {confidence.from_frozen(row).identity for row in prior}
    witnessed = [dict(row, verified_at=at.isoformat(), lock_commit=remote) for row in locked
                 if confidence.from_frozen(row).identity not in known and
                 model.when(row['frozen_at']) <= at < model.when(row['deadline_at'])]
    if not witnessed:
        return dict(state='WHOLE_SHORTLIST_NO_OPEN_ADDITIONS', commit=remote, added=0)
    commit, count = _append_document(store, day, pin, source, witnessed, locked=False)
    return dict(state='WHOLE_SHORTLIST_FROZEN' if count else 'WHOLE_SHORTLIST_CURRENT',
                commit=commit, lock_commit=remote, added=count,
                graded=sum(row['grade'] is not None for row in witnessed) if count == len(witnessed) else None)


def _publish_audit(store, body):
    path = _audit_path(body['day'])
    for attempt in range(2):
        parent = store.head()
        store.fetch(parent)
        raw = store.read_previous(parent, path)
        if raw:
            present = public._json(raw)
            public.need(present['schema'] == confidence.AUDIT_SCHEMA and present['day'] == body['day'],
                        'CONFIDENCE_AUDIT_SCHEMA')
            if all(present[key] == body[key] for key in ('groups', 'paired', 'official_archive_commit')):
                return 'WHOLE_SHORTLIST_ACCURACY_CURRENT'
            if model.when(present['checked_at']) >= model.when(body['checked_at']):
                return 'WHOLE_SHORTLIST_ACCURACY_NEWER'
        commit, payload = public._commit_projection(store, parent, path, body)
        try:
            public._push_projection(store, parent, path, commit, payload)
        except ValueError as error:
            if attempt or str(error) not in _RETRY:
                raise
        else:
            return 'WHOLE_SHORTLIST_ACCURACY_PUBLISHED'
    raise AssertionError('unreachable')


def run(repo, root, private, day, clock, *, progress, skip_current=False):
    now = clock()
    public.need(day <= now.astimezone(JST).date().isoformat(), 'CONFIDENCE_FUTURE_DAY')
    store = public.PublicForecastGit(repo)
    source = store.head()
    public.need(source is not None, 'CONFIDENCE_FORECAST_BRANCH')
    store.fetch(source)
    coverage = Counter()
    result = _read_archive(root, private, store, source, day, now, clock, progress, coverage, skip_current=skip_current)
    if result is None:
        return dict(schema=confidence.SCHEMA, day=day, publication=dict(state='WHOLE_SHORTLIST_CURRENT', commit=source))
    pin, issued, observations, targets, initial = result
    progress('freeze_whole_shortlist')
    later = _publish_frozen(store, day, pin, source, targets, clock)
    added = initial['added'] + later['added']
    publication = dict(later if later['added'] or not initial['added'] else initial,
                       added=added, graded=(initial.get('graded') or 0) + (later.get('graded') or 0))
    if added:
        publication['state'] = 'WHOLE_SHORTLIST_FROZEN'
    progress('whole_shortlist_accuracy')
    reports, audit = {}, {}
    for date_key, rows in issued.items():
        if not rows:
            continue
        measured = confidence.score_frozen(rows, observations)
        body = dict(schema=confidence.AUDIT_SCHEMA, day=date_key, checked_at=now.isoformat(),
                    source_commit=source, official_archive_commit=pin, **measured)
        audit[date_key] = _publish_audit(store, body)
        reports[date_key] = measured
    cohorts = Counter(observation.selection.model for observation in observations)
    return dict(schema=confidence.SCHEMA, day=day, source_commit=source, official_archive_commit=pin,
                publication=publication, audit=audit, official_observations=dict(cohorts), coverage=dict(coverage),
                **reports.get(day, dict(groups=[], paired=[])))
