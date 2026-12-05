"""Walk-forward research on the ticket count of already preserved forecasts."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from math import fsum

from race_ai.keirin_official_nationwide_records import RecordStore
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest

from .evolution import MIN_TUNE_DAYS, MIN_TUNE_RACES
from .freeze import _git_pin
from .replay import JST, paired_day_interval
from .settlement import _official_finish, _official_lookups, _verified_payload
from .shadow_archive import prefetch_day_record_blobs, verify_day_records
from .ticket_selection import MAX_TICKETS, POLICY, make_selection, ranked_tickets


PUBLIC_SCHEMA = 'GORICAL_TICKET_POLICY_REVIEW_PUBLIC_V1'
SCOPE = 'RETROSPECTIVE_TICKET_COUNT_WALK_FORWARD'
TARGETS = (.18, .24, .30, .36)
_MIN_TRAIN_RACES = 20
_MIN_TRAIN_DAYS = 2
_MIN_PAIRED_DAYS = 2
_BIN_EDGES = tuple(i / 10 for i in range(1, 10))
_PRIOR_WEIGHT = 8
_MAX_DAYS = 14
_PROTOCOL_SHA = digest(dict(scope=SCOPE, version=2, baseline=POLICY, targets=TARGETS, bins=_BIN_EDGES,
                            prior_weight=_PRIOR_WEIGHT, min_train_races=_MIN_TRAIN_RACES,
                            min_train_days=_MIN_TRAIN_DAYS, min_paired_days=_MIN_PAIRED_DAYS,
                            min_screen_days=MIN_TUNE_DAYS, min_screen_races=MIN_TUNE_RACES,
                            screen='MAIN_HIT1_THEN_PAIRED_DAY_SELECTED_HIT_AND_COUNT',
                            weights='equal_per_race', cutoff='strict_input_clock',
                            candidate_probability='monotone_shrinkage', baselines_probability='mc_raw'))


@dataclass(frozen=True)
class _Result:
    available_at: datetime
    revision: str
    outcome: str | None


@dataclass(frozen=True)
class _Case:
    race_id: str
    day: str
    input_at: datetime
    origin_sha256: str
    forecast: dict
    revisions: tuple[_Result, ...]


def _ranked(forecast):
    return tuple(ranked_tickets(forecast)[:MAX_TICKETS])


def _bin(mass):
    return bisect_right(_BIN_EDGES, mass)


def _prefix_masses(forecast, ranked):
    law = forecast['trifecta']
    return [min(1., fsum(law[ticket] for ticket in ranked[:i])) for i in range(1, len(ranked) + 1)]


def _visible_result(case, at):
    return next((result for result in reversed(case.revisions) if result.available_at < at), None)


class _Calibration:
    def __init__(self):
        self.count = [0] * 10
        self.hits = [0] * 10
        self.days = Counter()
        self.races = 0

    def update(self, day, positions, ranked, outcome, change):
        if outcome is None:
            return
        self.races += change
        self.days[day] += change
        rank = ranked.index(outcome) if outcome in ranked else len(ranked)
        for index, group in enumerate(positions):
            weight = change * (MAX_TICKETS // len(ranked))
            self.count[group] += weight
            self.hits[group] += weight * (index >= rank)

    def rates(self):
        # Each race contributes exactly one unit across its 12 nested prefix
        # observations. Integer sufficient counts keep adds/removals exact.
        blocks = []
        prior = _PRIOR_WEIGHT * MAX_TICKETS
        for group, (count, hits) in enumerate(zip(self.count, self.hits)):
            blocks.append((group, group + 1, count + prior, hits + prior * (group + .5) / 10))
            while len(blocks) > 1 and blocks[-2][3] / blocks[-2][2] > blocks[-1][3] / blocks[-1][2]:
                right = blocks.pop()
                left = blocks.pop()
                blocks.append((left[0], right[1], left[2] + right[2], left[3] + right[3]))
        return [hits / weight for start, stop, weight, hits in blocks for _ in range(start, stop)]


def _add_score(totals, count, probabilities, main_hit, selected_hit):
    main_probability, selection_probability = probabilities
    totals.update(races=1, main_hits=main_hit, selection_hits=selected_hit, tickets=count)
    totals['main_brier'] += (main_probability - main_hit) ** 2
    totals['selection_brier'] += (selection_probability - selected_hit) ** 2


def _averages(totals):
    names = dict(main_hits='main_hit1', selection_hits='selection_hit', tickets='average_tickets',
                 main_brier='main_brier', selection_brier='selection_brier')
    return {arm: dict(races=row['races'], **{dest: row[src] / row['races'] for src, dest in names.items()})
            for arm, row in totals.items() if row['races']}


def _screen_candidate(current, proposed, by_day):
    if (not current or not proposed or len(by_day) < MIN_TUNE_DAYS
            or current['races'] < MIN_TUNE_RACES or proposed['races'] != current['races']):
        return {'state': 'HELD_INSUFFICIENT_PAIRED_HISTORY'}
    both = paired_day_interval(by_day)
    if proposed['main_hit1'] != current['main_hit1']:
        state = 'REJECTED_MAIN_RANK_CHANGED'
    elif both[1] < 0:
        state = 'REJECTED_SELECTED_HIT_REGRESSION'
    elif proposed['average_tickets'] > current['average_tickets']:
        state = 'REJECTED_TICKET_COUNT_REGRESSION'
    elif proposed['selection_brier'] > current['selection_brier']:
        state = 'REJECTED_SELECTION_CALIBRATION_REGRESSION'
    elif (both[0] >= 0 and (both[0] > 0 or proposed['average_tickets'] < current['average_tickets'])):
        state = 'INDEPENDENT_FUTURE_VALIDATION_REQUIRED'
    else:
        state = 'HELD_SELECTION_GAIN_UNCERTAIN'
    return dict(state=state, selected_hit_difference_ci95=both)


def _report(cases, days, pin, counts, *, at):
    counts.setdefault('scored_races', 0)
    counts.setdefault('candidate_paired_races', 0)
    ranked, masses, positions = {}, {}, {}
    for case in cases:
        key = case.race_id
        ranked[key] = _ranked(case.forecast)
        masses[key] = _prefix_masses(case.forecast, ranked[key])
        positions[key] = [_bin(mass) for mass in masses[key]]
    calibration = _Calibration()
    events = sorted((result.available_at, case.race_id, case.day, index, result.outcome)
                    for case in cases for index, result in enumerate(case.revisions))
    training, event = {}, 0
    defaults, paired = defaultdict(Counter), defaultdict(Counter)
    paired_hits = defaultdict(lambda: defaultdict(list))
    scored_days, paired_days = set(), set()
    for case in sorted(cases, key=lambda item: (item.input_at, item.race_id)):
        key = case.race_id
        while event < len(events) and events[event][0] < case.input_at:
            _, prior_key, prior_day, _, outcome = events[event]
            if prior_key in training:
                calibration.update(prior_day, positions[prior_key], ranked[prior_key], training[prior_key], -1)
            calibration.update(prior_day, positions[prior_key], ranked[prior_key], outcome, 1)
            training[prior_key] = outcome
            event += 1
        final = _visible_result(case, at)
        if final is None or final.outcome is None:
            continue
        scored_days.add(case.day)
        counts['scored_races'] += 1
        picks = ranked[key]
        main_hit = picks[0] == final.outcome
        base_count = len(make_selection(case.forecast)['tickets'])

        def score(totals, arm, count, probability):
            _add_score(totals[arm], count, (masses[key][0], probability), main_hit, final.outcome in picks[:count])

        score(defaults, POLICY, base_count, masses[key][base_count - 1])
        score(defaults, 'fixed-top4', 4, masses[key][3])
        if calibration.races < _MIN_TRAIN_RACES or sum(n > 0 for n in calibration.days.values()) < _MIN_TRAIN_DAYS:
            continue
        paired_days.add(case.day)
        counts['candidate_paired_races'] += 1
        score(paired, POLICY, base_count, masses[key][base_count - 1])
        score(paired, 'fixed-top4', 4, masses[key][3])
        rates = calibration.rates()
        calibrated = [rates[group] for group in positions[key]]
        limit = sum(case.forecast['trifecta'][ticket] > 0 for ticket in picks)
        for threshold in TARGETS:
            count = next((i for i, point in enumerate(calibrated[:limit], 1) if point >= threshold), limit)
            arm = f'calibrated-{threshold:.2f}'
            score(paired, arm, count, calibrated[count - 1])
            paired_hits[arm][case.day].append((final.outcome in picks[:count], final.outcome in picks[:base_count]))

    counts['scored_days'] = len(scored_days)
    counts['candidate_paired_days'] = len(paired_days)
    counts['result_pending_or_held'] = len(cases) - counts['scored_races']
    compared = _averages(paired)
    decisions = {arm: _screen_candidate(compared.get(POLICY), compared.get(arm), paired_hits.get(arm, {}))
                 for arm in (f'calibrated-{threshold:.2f}' for threshold in TARGETS)}
    bindings = [(case.origin_sha256, [(row.available_at.isoformat(), row.revision) for row in case.revisions])
                for case in sorted(cases, key=lambda item: item.race_id)]
    public = dict(schema=PUBLIC_SCHEMA, scope=SCOPE, days=list(days), index_commit=pin, counts=dict(counts),
                  protocol_sha256=_PROTOCOL_SHA, input_binding_sha256=digest(bindings),
                  state=('REPLAYED_RESEARCH_ONLY' if len(paired_days) >= _MIN_PAIRED_DAYS else
                         'HELD_INSUFFICIENT_CHRONOLOGICAL_SUPPORT'))
    public['evaluation_sha256'] = digest(public)
    private = dict(public, default_scores=_averages(defaults), paired_scores=compared,
                   candidate_decisions=decisions, operational_policy_changed=False)
    return public, private


def _case(store, payload, proof, private_pem, at, final_lookup, counts):
    race = payload['race_id']
    forecast = payload['forecast']
    make_selection(forecast)  # Verify the complete law using the production rule.
    input_at = clock(payload['input_at'])
    if not input_at <= clock(proof['latest_server_evidence_at']) < at:
        raise ValueError('GORICAL_TICKET_REVIEW_FORECAST_CLOCK')
    versions = [(clock(row['observed_at']), checked_sha(row['evidence_sha256']))
                for row in store.index['results'].get(race, ()) if clock(row['observed_at']) < at]
    if any(left[0] >= right[0] for left, right in zip(versions, versions[1:])):
        raise ValueError('GORICAL_TICKET_REVIEW_RESULT_CLOCK')
    revisions = []
    for index, (available, expected) in enumerate(versions):
        # Reconstruct a superseded label only up to the next strict official
        # boundary. Both the old and corrected truths are authenticated.
        last = index == len(versions) - 1
        as_of = at if last else versions[index + 1][0]
        lookup = final_lookup if last else _official_lookups(store, private_pem, as_of)[0]
        _, _, revision, admitted = _official_finish(payload, lookup, as_of)
        outcome = None
        if admitted is not None and revision == expected:
            truth, result, _ = admitted
            if (clock(result['result_at']) == available
                    and {str(car['number']) for car in truth['entrants']} == set(forecast['marginals'])):
                outcome = '-'.join(map(str, truth['finish'][:3]))
        revisions.append(_Result(available, expected, outcome))
        counts['official_revisions_checked'] += 1
        counts['official_revisions_held'] += outcome is None
    return _Case(race, payload['day_jst'], input_at, proof['evidence_sha256'], forecast, tuple(revisions))


def run_ticket_policy_review(repo, days, index_commit, private_pem, *, at):
    """Evaluate fixed ticket thresholds on independently preserved, closed JST days."""
    if not isinstance(at, datetime) or at.utcoffset() is None or not private_pem:
        raise ValueError('GORICAL_TICKET_REVIEW_RUNTIME')
    at = at.astimezone(timezone.utc)
    pin = _git_pin(index_commit)
    parsed = [checked_day(day) for day in days]
    if (not 1 <= len(parsed) <= _MAX_DAYS or len(set(parsed)) != len(parsed)
            or any(day >= at.astimezone(JST).date() for day in parsed)):
        raise ValueError('GORICAL_TICKET_REVIEW_CLOSED_DAYS')
    days = tuple(day.isoformat() for day in sorted(parsed))
    counts = Counter(dict.fromkeys(('verified_originals', 'originals_held', 'duplicate_originals_ignored',
                                    'conflicting_originals', 'cases_held', 'official_revisions_checked',
                                    'official_revisions_held'), 0))
    cases = []
    for day in days:
        store = RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
        if store.head != pin:
            raise ValueError('GORICAL_TICKET_REVIEW_ARCHIVE_PIN')
        prefetch_day_record_blobs(repo, pin, day)
        seen, held, archive_holds = {}, set(), Counter()
        races = {}
        for row, raw, proof in verify_day_records(repo, pin, day, holds=archive_holds):
            try:
                row, payload = _verified_payload(row, raw, proof, day, private_pem)
                race, slot = payload['race_id'], row['slot_sha256']
                identity = row['cipher_sha256'], proof['evidence_sha256']
                if slot in seen:
                    if seen[slot][0] == identity:
                        counts['duplicate_originals_ignored'] += 1
                    else:
                        held.update((race, seen[slot][1]['race_id']))
                    continue
                if race in races:
                    held.add(race)
                seen[slot] = identity, payload, proof
                races[race] = slot
            except (KeyError, TypeError, ValueError, OSError):
                counts['originals_held'] += 1
        counts['originals_held'] += sum(archive_holds.values())
        counts['conflicting_originals'] += len(held)
        admitted = [(payload, proof) for _, payload, proof in seen.values() if payload['race_id'] not in held]
        if not admitted:
            continue
        lookup = _official_lookups(store, private_pem, at)[0]
        for payload, proof in admitted:
            counts['verified_originals'] += 1
            try:
                cases.append(_case(store, payload, proof, private_pem, at, lookup, counts))
            except (KeyError, TypeError, ValueError, OSError):
                counts['cases_held'] += 1
    return _report(cases, days, pin, counts, at=at)
