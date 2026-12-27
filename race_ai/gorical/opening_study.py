"""Offline starting-marker and opening-placement research for one racecourse."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from math import fsum, isclose, isfinite, log, sqrt
from statistics import mean
import re

import numpy as np

from . import model
from .replay import MIN_LAG_DAYS, SMOOTHING, _boundary, _summarize, day_total_interval, race_metrics, seed_for


_SHA = re.compile(r"[a-f0-9]{64}")
_RACE_ID = re.compile(r"20[0-9]{8}(?:0[1-9]|1[0-2])")
_MARKERS = {"S": ("INITIAL", {"result_S_marker"}),
            "H": ("FINAL_HOME", {"result_H_marker", "winticket_result_H"}),
            "B": ("FINAL_BACK", {"result_B_marker", "winticket_result_B"})}
_TEMPERATURES = (0.5, 1.0, 1.5, 2.0)
_MIN_HISTORY = 2


@dataclass(frozen=True)
class Window:
    first: date = date(2023, 12, 6)
    fit_through: date = date(2025, 12, 5)
    tune_through: date = date(2026, 6, 5)
    last: date = date(2026, 12, 5)

    def __post_init__(self):
        if not self.first <= self.fit_through < self.tune_through < self.last:
            raise ValueError("opening study dates must define three ordered periods")

    def assign(self, day):
        if not self.first <= day <= self.last:
            return None
        if day <= self.fit_through:
            return "fit"
        if day <= self.tune_through:
            return "tune"
        return "test"


@dataclass(frozen=True)
class Race:
    race_id: str
    day: date
    sex: str
    race_class: str
    grade: str
    roster: tuple
    scratches: tuple
    finish: tuple | None
    podium: tuple | None
    markers: dict
    reviewed_leaders: dict
    observed_initial: bool
    published_lines: tuple
    outcome_state: str
    evidence_state: str | None


def _identity(raw):
    if type(raw) not in (str, int):
        return None
    key = str(raw).strip()
    return str(int(key)) if re.fullmatch(r"[0-9]{4,8}", key) and int(key) else None


def parse_race(row, metadata):
    """Keep pre-race classification, reported result marks and reviewed phases distinct."""
    rid, day = row["race_id"], date.fromisoformat(row["race_date"])
    if not _RACE_ID.fullmatch(rid) or rid[:8] != day.strftime("%Y%m%d"):
        raise ValueError("opening study race ID/date mismatch")
    source = metadata.get("source_sha256")
    bound = type(source) is str and bool(_SHA.fullmatch(source))
    sex = metadata.get("sex") if bound else None
    if sex not in {"male", "female"}:
        sex = "unknown"
    riders = row["riders"]
    cars = {rider["car"] for rider in riders}
    if len(cars) != len(riders) or any(type(car) is not int or not 1 <= car <= 9 for car in cars):
        raise ValueError("opening study roster car numbers")
    started = {rider["car"] for rider in riders if rider.get("started") is True}
    roster = tuple(sorted((rider["car"], _identity(rider.get("registration"))) for rider in riders
                          if rider["car"] in started))
    scratches = tuple(sorted(cars - started))
    ranks = {rider["car"]: rider.get("finish_rank") for rider in riders if rider["car"] in started}
    official_state = metadata.get("race_status") if bound else None
    finish = None
    if official_state == "cancelled":
        state = "cancelled"
    elif official_state == "conflict":
        state = "source_conflict"
    elif row.get("result_state") not in {"resolved", "ended_cross_source"}:
        state = "result_missing"
    elif len(row.get("winners", [])) > 1:
        state = "dead_heat"
    elif any(rider.get("result_incident") for rider in riders if rider["car"] in started):
        state = "incident_or_disqualification"
    elif (not 3 <= len(started) <= 9 or any(type(rank) is not int for rank in ranks.values())
          or set(ranks.values()) != set(range(1, len(started) + 1))):
        state = "incomplete_finish"
    else:
        state = "ordered_finish"
        finish = tuple(sorted(ranks, key=ranks.get))
    podium = None
    if state in {"ordered_finish", "incident_or_disqualification", "incomplete_finish", "dead_heat"}:
        leaders = [tuple(car for car, value in ranks.items() if value == rank) for rank in (1, 2, 3)]
        if all(len(leader) == 1 for leader in leaders):
            order = tuple(leader[0] for leader in leaders)
            published = row.get("published_podium")
            if len(started) >= 3 and (published is None or order == tuple(published)):
                podium = order
    if official_state != "scorable":
        # A locally parsed order does not supersede a source hold in the census.
        finish, podium = None, None
    checkpoint = row.get("checkpoints") or {}
    markers, reviewed = {}, {}
    for key, (phase, sources) in _MARKERS.items():
        item = checkpoint.get(phase) or {}
        observed = item.get("cars") or []
        if item.get("source") in sources and len(observed) == 1 and observed[0] in started:
            markers[key] = observed[0]
    for phase in model.PHASES[:-1]:
        item = checkpoint.get(phase) or {}
        observed = item.get("cars") or []
        if (item.get("source") == "reviewed_video" and observed
                and len(set(observed)) == len(observed) and set(observed) <= started):
            reviewed[phase] = tuple(observed)
    raw_lines = row.get("published_line_groups") or []
    groups = tuple(tuple(group) for group in raw_lines)
    flat = [car for group in groups for car in group]
    lines = groups if len(flat) == len(started) and set(flat) == started and all(groups) else ()
    return Race(rid, day, sex, (metadata.get("race_class") if bound else None) or "unknown",
                (metadata.get("meeting_grade") if bound else None) or row.get("winticket_race_grade") or "unknown",
                roster, scratches, finish, podium, markers, reviewed,
                bool(started) and len(reviewed.get("INITIAL", ())) == len(started),
                lines, state, official_state)


def _add_record(book, key, won):
    tally = book[key]
    tally[0] += int(won)
    tally[1] += 1


@dataclass
class OpeningModels:
    car: dict
    rider: dict
    temperatures: dict

    def samples(self, race, arm):
        if arm not in ("A", "B"):
            raise ValueError("unknown opening-marker model")
        book = self.car if arm == "A" else self.rider
        minimum = 1 if arm == "A" else _MIN_HISTORY
        return {str(car): book[key] for car, identity in race.roster
                if (key := car if arm == "A" else identity) in book and book[key][1] >= minimum}

    def probabilities(self, race, arm, *, temperature=None):
        """Rank by marked wins relative to uniform opportunities on observed starts.

        Unseen entrants have zero fitted log effect. No absent S count is filled.
        """
        samples = self.samples(race, arm)
        power = self.temperatures[arm] if temperature is None else temperature
        weights = {str(car): 1.0 for car, _ in race.roster}
        for car, (hits, _, expected) in samples.items():
            weights[car] = ((hits + 1) / (expected + 1)) ** power
        total = fsum(weights.values())
        return {car: weight / total for car, weight in weights.items()} if total else {}


def _marker_eligible(race):
    return (race.sex == "male" and len(race.roster) >= 3 and "S" in race.markers
            and race.evidence_state == "scorable" and race.outcome_state != "result_missing")


def fit_models(fit, tune):
    """Estimate from fit results and tune only one temperature per model."""
    fit = list(fit)
    tune = list(tune)
    if fit and tune and max(r.day for r in fit) >= min(r.day for r in tune):
        raise ValueError("fit and tuning races overlap chronologically")
    cars, riders = defaultdict(lambda: [0, 0, 0.]), defaultdict(lambda: [0, 0, 0.])
    for race in filter(_marker_eligible, fit):
        expected = 1 / len(race.roster)
        for car, identity in race.roster:
            won = car == race.markers["S"]
            for sample in (cars[car], riders[identity] if identity else None):
                if sample is None:
                    continue
                sample[0] += int(won)
                sample[1] += 1
                sample[2] += expected
    fitted = OpeningModels(dict(cars), dict(riders), {"A": 1.0, "B": 1.0})
    validation = list(filter(_marker_eligible, tune))
    if validation:
        for arm in fitted.temperatures:
            fitted.temperatures[arm] = min(_TEMPERATURES, key=lambda power: (
                fsum(-log(fitted.probabilities(race, arm, temperature=power)[str(race.markers["S"])])
                     for race in validation), abs(power - 1)))
    return fitted


def _marker_metrics(odds, car):
    scores = race_metrics(odds, [car], top_k=3)
    value = odds[str(car)]
    ahead = sum(p > value for p in odds.values())
    tied = sum(p == value for p in odds.values())
    for k in (1, 3):
        scores[f"hit{k}"] = min(tied, max(0, k - ahead)) / tied
    return scores


def marker_scores(races, fitted):
    """Compare both candidates and uniform on the same marked-start cohort."""
    primary = defaultdict(list)
    covered = defaultdict(list)
    paired = defaultdict(list)
    coverage = {arm: Counter() for arm in ("A", "B")}
    for race in filter(_marker_eligible, races):
        a, b = (fitted.probabilities(race, arm) for arm in ("A", "B"))
        scores = {arm: _marker_metrics(odds, race.markers["S"])
                  for arm, odds in (("A", a), ("B", b), ("uniform", dict.fromkeys(a, 1 / len(a))))}
        for arm, value in scores.items():
            primary[arm].append(value)
        support = {arm: len(fitted.samples(race, arm)) for arm in ("A", "B")}
        for arm, n in support.items():
            coverage[arm].update(starts=len(race.roster), supported_starts=n, partial_or_full_races=bool(n),
                                 all_supported_races=n == len(race.roster))
        if support["B"]:
            for arm, value in scores.items():
                covered[arm].append(value)
        paired[race.day].append(scores["B"]["log_loss"] - scores["A"]["log_loss"])
    return dict(marked_races=len(primary.get("A", [])), common_days=len(paired),
                feature_coverage={arm: dict(counters) for arm, counters in coverage.items()},
                arms={key: _summarize(values) for key, values in primary.items()},
                with_rider_history={key: _summarize(values) for key, values in covered.items()},
                b_minus_a_log_loss_ci95=day_total_interval(
                    {day: (fsum(values), len(values)) for day, values in paired.items()}))


def card_for(race, *, geometry=None):
    # Matches the existing date-lag secondary replay protocol. Midnight here
    # is an information boundary, not a recovered cutoff timestamp.
    context = {"venue": race.race_id[8:10], **(geometry or {})}
    entrants = [dict(number=car, rider_id=f"archive:{identity}" if identity else f"race:{race.race_id}:{car}")
                for car, identity in race.roster]
    return dict(race_id=race.race_id, scope="SECONDARY_OPENING_MARKER_REPLAY",
                cutoff_at=_boundary(race.day), entrants=entrants, context=context)


def history_row(race):
    if race.finish is None:
        raise ValueError("only strictly ordered results enter this replay history")
    return dict(card_for(race), finish=race.finish, activity_day=race.day.isoformat(),
                available_at=_boundary(race.day + timedelta(days=MIN_LAG_DAYS - 1)),
                back_leader=race.markers.get("B"), back_leader_source="secondary_archive")


def _distributions(orders, cars):
    finish = orders[-1]
    return dict(trifecta=model._distribution(finish, cars, 3),
                phases={phase: model._probability_table(ordered, cars)["leader"]
                        for phase, ordered in zip(model.PHASES, orders, strict=True)},
                opening_orders=len(np.unique(orders[0], axis=0)),
                top3={str(car): float((finish[:, :3] == car).any(axis=1).mean()) for car in cars})


def simulate_pair(race, history, prior, config, *, geometry=None):
    """Feed a categorical opening prior through GORICAL's existing Gumbel ordering.

    The engine samples multiple lineup candidates, then simulates each through
    all six phases. This provisional prior targets recorded S marks.
    """
    card, as_of = model._card(card_for(race, geometry=geometry))
    cars = list(card["cars"])
    if (set(prior) != set(map(str, cars)) or any(not isfinite(p) or p <= 0 for p in prior.values())
            or not isclose(fsum(prior.values()), 1, abs_tol=1e-9)
            or config.trials > model._MAX_MOTION_BATCH or config.max_trials != config.trials
            or config.tolerance is not None):
        raise ValueError("opening prior or fixed simulation budget invalid")
    admitted, _ = model._admit_history(history, card["race_id"], as_of)
    states = model._rider_state(card, admitted, as_of, config)
    offsets = np.array([log(prior[str(car)]) - states[car]["early_tendency"] * 2 for car in cars])
    seed = seed_for(race.race_id)
    output = []
    for opening in (None, offsets):
        orders, *_ = model._motion_batch(card, states, config, np.random.default_rng(seed), config.trials,
                                        initial_logit_offsets=opening)
        output.append(_distributions(orders, cars))
    return tuple(output)


def score_outcomes(race, prediction):
    podium = race.podium
    if podium is None:
        raise ValueError("opening study requires an undisputed official top three")
    scores = {
        "trifecta": race_metrics(prediction["trifecta"], podium),
        "winner": race_metrics(prediction["phases"]["GOAL"], podium[:1], top_k=3),
    }
    probabilities = prediction["top3"]
    picked = sorted(probabilities, key=lambda car: (-probabilities[car], car))[:3]
    scores["top3"] = dict(
        picked_hits=sum(int(car) in podium for car in picked),
        reliability=[(p, int(car) in podium) for car, p in probabilities.items()],
    )
    for marker, phase in (("S", "INITIAL"), ("H", "FINAL_HOME"), ("B", "FINAL_BACK")):
        if marker in race.markers:
            scores[marker + "_marker"] = race_metrics(prediction["phases"][phase], [race.markers[marker]], top_k=3)
    for phase, cars in race.reviewed_leaders.items():
        scores["reviewed_" + phase] = race_metrics(prediction["phases"][phase], [cars[0]], top_k=3)
    return scores


def _top3_terms(p, actual):
    q = min(1 - SMOOTHING, max(SMOOTHING, p))
    return (p - actual) ** 2, -log(q if actual else 1 - q)


def summarize_top3(rows):
    bins = defaultdict(lambda: [0., 0, 0])
    squared, losses = [], []
    for row in rows:
        for p, actual in row["reliability"]:
            bucket = bins[min(int(p * 10), 9)]
            bucket[0] += p
            bucket[1] += int(actual)
            bucket[2] += 1
            brier, loss = _top3_terms(p, actual)
            squared.append(brier)
            losses.append(loss)
    hits = sum(row["picked_hits"] for row in rows)
    return dict(races=len(rows), starts=len(squared), picked_hits=hits, picked_total=3 * len(rows),
                log_loss=mean(losses), brier=mean(squared),
                ece_10_equal_width=fsum(abs(total - actual) for total, actual, _ in bins.values()) / len(squared))


def _wilson(hits, n):
    if not n:
        return None
    z = 1.959963984540054
    observed = hits / n
    denominator = 1 + z * z / n
    midpoint = (observed + z * z / (2 * n)) / denominator
    spread = z * sqrt(observed * (1 - observed) / n + z * z / (4 * n * n)) / denominator
    return [max(0, midpoint - spread), min(1, midpoint + spread)]


def top3_conditions(races, fit):
    counts = defaultdict(lambda: [0, 0])
    abilities = defaultdict(lambda: [0, 0])
    for race in fit:
        if race.sex == "male" and race.podium:
            for car, rider in race.roster:
                if rider:
                    _add_record(abilities, rider, car in race.podium)
    matched = defaultdict(lambda: defaultdict(list))
    for race in races:
        if race.sex != "male" or race.podium is None:
            continue
        top = set(race.podium)
        roles = {car: (len(group), "solo" if len(group) == 1 else
                       "leader" if i == 0 else "second" if i == 1 else "third_or_later")
                 for group in race.published_lines for i, car in enumerate(group)}
        for car, _ in race.roster:
            for group, label in (("car", str(car)), ("field", str(len(race.roster))),
                                 ("grade", race.grade), ("class", race.race_class)):
                _add_record(counts, (group, label), car in top)
            for mark, leader in race.markers.items():
                _add_record(counts, (mark + "_marker", "marked" if leader == car else "others"), car in top)
            if car in roles:
                size, role = roles[car]
                _add_record(counts, ("unclocked_line_size", str(size)), car in top)
                _add_record(counts, ("unclocked_line_role", role), car in top)
            for phase, observed in race.reviewed_leaders.items():
                if len(observed) == len(race.roster):
                    _add_record(counts, (phase + "_reviewed_position", str(observed.index(car) + 1)), car in top)
        strength = {car: (abilities[rider][0] + 1) / (abilities[rider][1] + 2)
                    for car, rider in race.roster if rider in abilities and abilities[rider][1] >= _MIN_HISTORY}
        for mark, leader in race.markers.items():
            if leader not in strength:
                continue
            controls = [car for car, value in strength.items() if car != leader and
                        abs(value - strength[leader]) <= .15]
            if controls:
                matched[(mark, "same_race_and_historical_strength")][race.day].append(
                    int(leader in top) - mean(car in top for car in controls))
            line_controls = [car for car in controls if leader in roles and roles.get(car) == roles[leader]]
            if line_controls:
                matched[(mark, "also_same_unclocked_line_size_and_role")][race.day].append(
                    int(leader in top) - mean(car in top for car in line_controls))
    return dict(
        by_condition=[dict(group=group, value=value, top3=hits, starts=n, rate=hits / n, wilson_ci95=_wilson(hits, n))
                      for (group, value), (hits, n) in sorted(counts.items())],
        adjusted=[dict(marker=key, adjustment=adjustment, races=sum(map(len, days.values())), days=len(days),
                       risk_difference=mean(value for rows in days.values() for value in rows),
                       day_bootstrap_ci95=day_total_interval(
                           {day: (fsum(rows), len(rows)) for day, rows in days.items()}))
                  for (key, adjustment), days in sorted(matched.items())],
    )
