"""Append only independently read-back GORICAL trifectas to the public Site feed."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import re

from race_ai import keirin_public_forecasts as public
from race_ai.keirin_nationwide_forecast_view import MAX_RACES
from research.chatgpt_dt_r1.policy import RACE_TIMEZONE, check_race_day, checked_day, clock, digest

from .official import T15
from .publication import checked_packet
from .ticket_selection import MAX_TICKETS


SCHEMA = 'RACE_AI_KEIRIN_GORICAL_SITE_V1'
_FIELDS = {'race_id', 'cutoff_at', 'verified_at', 'trifecta'}
_TICKET = re.compile(r'[1-9]-[1-9]-[1-9]')
# Allow the existing Git writer's remote checks and write to complete by cutoff.
_WRITE_RESERVE = timedelta(minutes=2)
_RETRY = {'KEIRIN_NOTE_FEED_CONCURRENT_UPDATE', 'KEIRIN_NOTE_FEED_REMOTE_READBACK'}
# The parts of the protected P1 recipe that produce the forecast and its shortlist.
_RECIPE_FILES = (
    'race_ai/gorical/model.py',
    'race_ai/gorical/freeze.py',
    'race_ai/gorical/official.py',
    'race_ai/gorical/replay.py',
    'race_ai/gorical/ticket_selection.py',
    'race_ai/gorical/pairing.py',
    'research/chatgpt_dt_r1/official_history.py',
    'research/chatgpt_dt_r1/venues.py',
    'research/chatgpt_dt_r1/fixtures/venue_geometry.json',
    'scripts/keirin_gorical_shadow.py',
)


def _need(ok, reason):
    if not ok:
        raise ValueError('GORICAL_SITE_' + reason)


def checked(body):
    _need(type(body) is dict and body.keys() == {'schema', 'day', 'races'} and body['schema'] == SCHEMA,
          'FIELDS')
    day = checked_day(body['day']).isoformat()
    races = body['races']
    _need(type(races) is list and len(races) <= MAX_RACES, 'RACES')
    race_id_pattern = re.compile(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])')
    previous_id = ''
    for row in races:
        _need(type(row) is dict and row.keys() == _FIELDS, 'ROW_FIELDS')
        race_id, cutoff, verified, tickets = (row[k] for k in ('race_id', 'cutoff_at', 'verified_at', 'trifecta'))
        _need(type(race_id) is str and race_id_pattern.fullmatch(race_id) and previous_id < race_id,
              'RACE_ID')
        previous_id = race_id
        _need(clock(cutoff).isoformat() == cutoff and clock(verified).isoformat() == verified, 'CLOCK_FORMAT')
        check_race_day(day, cutoff)
        check_race_day(day, verified)
        _need(clock(verified) <= clock(cutoff) - T15, 'T15')
        _need(type(tickets) is list and 1 <= len(tickets) <= MAX_TICKETS and
              all(type(ticket) is str and _TICKET.fullmatch(ticket) and len(set(ticket.split('-'))) == 3
                  for ticket in tickets) and len(set(tickets)) == len(tickets), 'TICKETS')
    return body


def _now():
    return datetime.now(timezone.utc)


def _proposed(packet):
    checked_packet(packet)
    return {row['race_id']: {key: row[key] for key in _FIELDS} for row in packet['races']
            if 'ticket_selection' in row and row['result_status'] == 'PENDING'}


def _eligible(packet, proposed, at):
    _need(clock(packet['observed_at']) <= at, 'OBSERVATION_CLOCK')
    if at.astimezone(RACE_TIMEZONE).date().isoformat() != packet['day']:
        return {}
    return {rid: row for rid, row in proposed.items() if at + _WRITE_RESERVE < clock(row['cutoff_at'])}


def _document(day, rows):
    return checked(dict(schema=SCHEMA, day=day, races=[rows[rid] for rid in sorted(rows)]))


def preview(packet, *, now=_now):
    """Project eligible rows in memory without accessing the public Git store."""
    rows = _eligible(packet, _proposed(packet), clock(now().isoformat()))
    return _document(packet['day'], rows)


def _recipe_trees(repo, code_commits):
    from race_ai import keirin_nationwide_cipher_history as archive

    def read_tree(commit):
        try:
            status, tree = archive._cmd(repo, '--no-lazy-fetch', '--no-replace-objects', 'ls-tree', '-r', commit,
                                        '--', *_RECIPE_FILES, okay=True, timeout=3)
        except archive.GitCipherArchiveError:
            return None
        if status:
            return None
        entries = {path: blob for blob, _, path in (line.partition('\t') for line in tree.splitlines())}
        if entries.keys() == set(_RECIPE_FILES) and all(
                re.fullmatch(r'100(?:644|755) blob [0-9a-f]{40}', value) for value in entries.values()):
            return entries
        return {}

    trees = {commit: read_tree(commit) for commit in sorted(code_commits)}
    missing = [commit for commit, tree in trees.items() if tree is None]
    if missing:
        try:
            archive._remote(repo, synthetic_local=False)
            archive._cmd(repo, 'fetch', '--no-write-fetch-head', '--no-tags', '--depth=1', '--filter=blob:none',
                         'origin', *missing, timeout=8)
        except archive.GitCipherArchiveError:
            pass
        else:
            for commit in missing:
                trees[commit] = read_tree(commit)
    return trees


def calibration_revisions(repo, pin, day, private_pem, *, at, offered):
    """Resolve GORICAL recipe IDs for exact public slates using only protected originals."""
    from .freeze import ADAPTIVE_P1_CONFIG, _ADAPTIVE_MODEL_SUFFIX, _git_pin, _slot
    from .model import MODEL_VERSION, SimulationConfig
    from .settlement import _verified_payload
    from .shadow_archive import prefetch_day_record_blobs, verify_day_records
    from .ticket_selection import POLICY

    if not offered or not private_pem:
        return {}
    _git_pin(pin)
    _document(day, {rid: dict(row, race_id=rid) for rid, row in offered.items()})
    at = clock(at.isoformat())
    configs = {
        MODEL_VERSION: SimulationConfig().forecast_config(),
        MODEL_VERSION + _ADAPTIVE_MODEL_SUFFIX: ADAPTIVE_P1_CONFIG.forecast_config(),
    }
    by_slot = {_slot(day, race_id): race_id for race_id in offered}
    slots = set(by_slot)
    prefetch_day_record_blobs(repo, pin, day, slots=slots)
    verified, compatible = {}, {}
    for receipt, raw, proof in verify_day_records(repo, pin, day, slots=slots, holds=Counter()):
        try:
            independent_at = clock(proof['latest_server_evidence_at'])
            if independent_at > at or receipt['slot_sha256'] not in by_slot:
                continue
            _, payload = _verified_payload(receipt, raw, proof, day, private_pem)
            rid = payload['race_id']
            if by_slot[receipt['slot_sha256']] != rid:
                continue
            proof_id = receipt['cipher_sha256'], proof['evidence_sha256']
            verified.setdefault(rid, set()).add(proof_id)
            forecast, selection = payload['forecast'], payload['ticket_selection']
            version = forecast['model_version']
            numpy_version = forecast['simulation']['numpy_version']
            if (version in configs and forecast['config'] == configs[version] and selection['policy'] == POLICY
                    and re.fullmatch(r'[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}', numpy_version)
                    and offered[rid] == dict(cutoff_at=clock(payload['cutoff_at']).isoformat(),
                                             verified_at=independent_at.isoformat(), trifecta=selection['tickets'])):
                compatible[rid] = _git_pin(proof['code_sha']), version, numpy_version
        except (KeyError, OSError, OverflowError, TypeError, ValueError):
            continue
    compatible = {rid: match for rid, match in compatible.items() if len(verified[rid]) == 1}
    trees = _recipe_trees(repo, {code for code, _, _ in compatible.values()})
    return {rid: digest(dict(recipe='GORICAL_OFFICIAL_PRIOR_DAY_P1_V1', model_version=version,
                             config=configs[version], numpy_version=numpy_version,
                             ticket_selection_policy=POLICY, sources=trees[code]))
            for rid, (code, version, numpy_version) in compatible.items() if trees[code]}


def scheduled_recovery_scope(repo, day, pin, *, at, store=None):
    """Find still-open origins that may need publication without decrypting forecasts."""
    from race_ai import keirin_official_nationwide_records as official

    from .freeze import _slot
    from .shadow_archive import PREFIX, _origin_paths

    day = checked_day(day).isoformat()
    _need(at.astimezone(RACE_TIMEZONE).date().isoformat() == day, 'RECOVERY_DAY')
    store = store or public.PublicForecastGit(repo)
    head = store.head()
    _need(head is not None, 'PUBLIC_BRANCH_REQUIRED')
    previous = public._previous_candidates(store, head, f'gorical/{day}.json', day, checked)
    published = {row['race_id']: clock(row['cutoff_at']) for row in previous['races']} if previous else {}
    sources = official.RecordStore(repo, day, index_commit=pin).index['originals']
    slots = set()
    for race_id, meta in sources.items():
        cutoff = clock(meta['cutoff_at'])
        if published.get(race_id) == cutoff or not (clock(meta['observed_at']) <= at < cutoff - _WRITE_RESERVE):
            continue
        slots.add(_slot(day, race_id))
    if slots:
        paths = set(_origin_paths(repo, pin, day))
        slots = {slot for slot in slots if f'{PREFIX}/{day}/{slot}.origin.json' in paths}
    return slots, dict(state='GORICAL_SITE_CURRENT', day_jst=day, added_races=0, published_races=len(published),
                       commit=head, reason='NO_UNPUBLISHED_OPEN_ORIGINS')


def publish(repo, packet, *, store=None, now=_now):
    """Use the existing canonical public branch and change only the daily GORICAL file."""
    proposed = _proposed(packet)
    day = packet['day']
    path = f'gorical/{day}.json'
    store = store or public.PublicForecastGit(repo)
    parent = store.head()
    _need(parent is not None, 'PUBLIC_BRANCH_REQUIRED')
    previous = public._previous_candidates(store, parent, path, day, checked)
    prior = {row['race_id']: row for row in previous['races']} if previous else {}
    for attempt in range(2):
        _need(all(prior[rid] == proposed[rid] for rid in prior.keys() & proposed.keys()), 'IMMUTABLE_ROW')
        at = clock(now().isoformat())
        additions = {rid: row for rid, row in _eligible(packet, proposed, at).items() if rid not in prior}
        if not additions:
            return dict(state='GORICAL_SITE_CURRENT', day_jst=day, added_races=0,
                        published_races=len(prior), commit=parent)
        merged = prior | additions
        body = _document(day, merged)
        commit, raw = public._commit_projection(store, parent, path, body)
        cutoff = min(clock(row['cutoff_at']) for row in additions.values())
        before_push = clock(now().isoformat())
        _need(at <= before_push and before_push + _WRITE_RESERVE < cutoff, 'CUTOFF')
        try:
            public._push_projection(store, parent, path, commit, raw)
        except ValueError as error:
            if attempt or str(error) not in _RETRY:
                raise
            head = store.head()
            if head is None or head == parent:
                raise
            previous = public._previous_candidates(store, head, path, day, checked)
            pushed = str(error) == 'KEIRIN_NOTE_FEED_REMOTE_READBACK'
            ancestor = commit if pushed else parent
            if ancestor is not None:
                store.run(['merge-base', '--is-ancestor', ancestor, head])
            retained = {row['race_id']: row for row in previous['races']} if previous else {}
            required = merged if pushed else prior
            _need(all(retained.get(rid) == row for rid, row in required.items()), 'HISTORY_CHANGED')
            if not pushed:
                parent, prior = head, retained
                continue
            commit, merged = head, retained
        readback = clock(now().isoformat())
        confirmed = before_push <= readback < cutoff
        return dict(state='GORICAL_SITE_UPDATED' if confirmed else 'GORICAL_SITE_READBACK_AFTER_CUTOFF',
                    day_jst=day, added_races=len(additions), published_races=len(merged), commit=commit,
                    read_back_at=readback.isoformat(), read_back_before_cutoff=confirmed)
