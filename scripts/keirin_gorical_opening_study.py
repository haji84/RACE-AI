"""Run an offline opening-marker study with resumable, private pair scoring."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, timedelta
from hashlib import file_digest, sha256
from math import fsum
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile
import gzip
import json
import os
import re
import sys

import numpy as np

from race_ai.gorical import model, opening_study as study, replay


def _jsonl(path):
    read = gzip.open if path.suffix == ".gz" else open
    with read(path, "rt", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                yield json.loads(line)


def _sha(path):
    with open(path, "rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _atomic_json(path, value):
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump(value, handle, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def _normalized_result(row, program):
    """Read the existing result-table supplement without making a pre-race card."""
    if row.get("result_state") != "single_source_settled":
        return row
    order = row["display_finish_order"]
    podiums = row["winning_3t"]
    if (program.get("source_sha256") != row["recorded_result_source_sha256"]
            or len(order) < 3 or set(order) != set(row["table_car_numbers"])
            or len(order) != len(set(order)) or podiums != [order[:3]]):
        raise ValueError("published result-table supplement does not bind to the census")
    return dict(row, result_state="resolved", winners=order[:1], published_podium=order[:3],
                riders=[dict(car=car, started=True, finish_rank=rank) for rank, car in enumerate(order, 1)])


def _load(args, window):
    programs = json.loads(args.programs.read_text(encoding="utf-8"))
    programs = {rid: values for rid, values in programs.items()
                if rid[8:10] == args.venue
                and window.assign(date(int(rid[:4]), int(rid[4:6]), int(rid[6:8])))}
    rows = {}
    for path in [args.ledger, *args.results]:
        for row in _jsonl(path):
            rid = row["race_id"]
            if rid not in programs:
                continue
            if rid in rows:
                raise ValueError(f"duplicate study ledger race {rid}")
            rows[rid] = study.parse_race(_normalized_result(row, programs[rid]), programs[rid])
    return programs, rows


def _inventory(programs, rows, window):
    coverage = {period: Counter() for period in ("fit", "tune", "test")}
    classifications = Counter()
    outcomes = Counter()
    phases = Counter()
    fields = Counter()
    grades = Counter()
    classes = Counter()
    for rid, program in programs.items():
        sex = program.get("sex", "unknown")
        if sex not in {"male", "female", "unknown"}:
            raise ValueError(f"invalid census classification {rid}")
        day = date(int(rid[:4]), int(rid[4:6]), int(rid[6:8]))
        block = coverage[window.assign(day)]
        classifications[sex] += 1
        block[sex] += 1
        state = program.get("race_status")
        if state not in {"scorable", "held", "cancelled", "conflict"}:
            raise ValueError(f"invalid census status {rid}")
        outcomes[sex, state] += 1
        if sex != "male":
            continue
        row = rows.get(rid)
        grades[(program.get("meeting_grade") or (row.grade if row else "unknown"))] += 1
        classes[(program.get("race_class") or "unknown")] += 1
        block["male_results_in_census"] += state == "scorable"
        if state == "cancelled":
            block["cancelled_calendar_slots"] += 1
        if row is None:
            block["no_normalized_roster"] += 1
            continue
        if row.sex != "male":
            raise ValueError(f"male ledger row has unbound classification {rid}")
        block["male_ledger"] += 1
        block[row.outcome_state] += 1
        if state == "cancelled":
            continue
        fields[str(len(row.roster)) if row.roster else "unknown"] += 1
        block["male_entrant_starts"] += len(row.roster)
        block["male_starts_with_registration"] += sum(key is not None for _, key in row.roster)
        block["archived_lines_unclocked"] += bool(row.published_lines)
        block["races_with_scratches"] += bool(row.scratches)
        block["scratches"] += len(row.scratches)
        block["strict_admitted_history_candidate"] += row.finish is not None
        block["usable_unique_podium"] += row.podium is not None
        block["reviewed_full_initial"] += row.observed_initial
        for flag in row.markers:
            block[flag + "_marker"] += 1
        block["admitted_S_marker"] += study._marker_eligible(row)
        phases.update(row.reviewed_leaders.keys())
    return dict(
        known_calendar_slots=len(programs),
        classification=dict(classifications),
        male_count_bounds_in_enumerated_slots=[classifications["male"],
                                                classifications["male"] + classifications["unknown"]],
        result_available={sex: outcomes[sex, "scorable"] for sex in classifications},
        result_held={sex: outcomes[sex, "held"] + outcomes[sex, "conflict"] for sex in classifications},
        cancelled={sex: outcomes[sex, "cancelled"] for sex in classifications},
        normalized_ledgers=len(rows),
        male_field_sizes=dict(fields),
        male_grade=dict(grades),
        male_class=dict(classes),
        male_reviewed_phase_records=dict(phases),
        chronological_coverage={key: dict(value) for key, value in coverage.items()},
    )


def _candidates(args, basis, final, past, fitted, arm, config):
    results = {"control": defaultdict(list), "opening_prior": defaultdict(list)}
    deltas = defaultdict(lambda: defaultdict(list))
    opening_orders = defaultdict(list)
    skipped = Counter()
    cases = 0
    days = set()
    cached = 0
    fingerprint = sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
    for race in sorted(final, key=lambda item: (item.day, item.race_id)):
        if race.sex != "male":
            continue
        if race.podium is None:
            reason = race.outcome_state if race.evidence_state == "scorable" else race.evidence_state
            skipped[reason or "unbound_source"] += 1
            continue
        if len(race.roster) < 3:
            skipped["unsupported_field"] += 1
            continue
        path = args.checkpoints / fingerprint / (race.race_id + ".json")
        if path.exists():
            entry = json.loads(path.read_text(encoding="utf-8"))
            if entry["basis"] != fingerprint or entry["race_id"] != race.race_id:
                raise ValueError(f"opening study checkpoint mismatch {path.name}")
            cached += 1
        else:
            try:
                history = [item for day, item in past if day <= race.day - timedelta(days=replay.MIN_LAG_DAYS)]
                arm_predictions = study.simulate_pair(
                    race, history, fitted.probabilities(race, arm), config, geometry=basis["geometry"])
            except ValueError as error:
                if str(error) != "GORICAL_MOTION_CHECKPOINT_UNREACHABLE_WITHIN_STEP_BUDGET":
                    raise
                skipped["simulation_crossing_failure"] += 1
                continue
            entry = dict(basis=fingerprint, race_id=race.race_id, scores=[
                study.score_outcomes(race, prediction) for prediction in arm_predictions],
                opening_orders=[prediction["opening_orders"] for prediction in arm_predictions])
            _atomic_json(path, entry)
        cases += 1
        days.add(race.day)
        for name, scores, orders in zip(results, entry["scores"], entry["opening_orders"], strict=True):
            opening_orders[name].append(orders)
            for outcome, metrics in scores.items():
                results[name][outcome].append(metrics)
        for outcome, baseline in entry["scores"][0].items():
            candidate = entry["scores"][1][outcome]
            if outcome == "top3":
                deltas["top3_hit_share"][race.day].append((candidate["picked_hits"] - baseline["picked_hits"]) / 3)
                for label, column in (("top3_brier", 0), ("top3_log_loss", 1)):
                    deltas[label][race.day].extend(
                        study._top3_terms(p, actual)[column] - study._top3_terms(q, reference)[column]
                        for (p, actual), (q, reference) in zip(candidate["reliability"], baseline["reliability"], strict=True))
                continue
            for metric in ("log_loss", "brier", "hit1"):
                deltas[f"{outcome}_{metric}"][race.day].append(candidate[metric] - baseline[metric])
    print(f"paired evaluated={cases}, calendar days={len(days)}, private checkpoints reused={cached}", file=sys.stderr)
    return dict(
        paired_races=cases,
        paired_days=len(days),
        excluded_normalized_male_races=dict(skipped),
        mean_distinct_sampled_openings={name: mean(values) for name, values in opening_orders.items()},
        arms={name: {outcome: (study.summarize_top3(values) if outcome == "top3" else replay._summarize(values))
                     for outcome, values in outcomes.items()} for name, outcomes in results.items()},
        opening_minus_control={
            key: dict(mean=mean(delta for values in days.values() for delta in values),
                      day_bootstrap_ci95=replay.day_total_interval(
                          {day: (fsum(values), len(values)) for day, values in days.items()}))
            for key, days in deltas.items()
        },
    )


def main(argv=None):
    defaults = study.Window()
    parser = ArgumentParser(description=__doc__)
    for option, value in asdict(defaults).items():
        parser.add_argument("--" + option.replace("_", "-"), default=value, type=date.fromisoformat)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--programs", type=Path, required=True, help="Source-pinned private calendar and class index")
    parser.add_argument("--results", type=Path, action="append", default=[], help="Additional normalized results")
    parser.add_argument("--venue", default="74")
    parser.add_argument("--geometry", type=Path, help="Verified lap_m, straight_m, bank_angle_deg and source URL")
    parser.add_argument("--trials", type=int, default=1000)
    parser.add_argument("--checkpoints", type=Path, required=True, help="Private storage outside the checkout")
    parser.add_argument("--output", type=Path, required=True, help="Aggregate JSON only")
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch("[0-9]{2}", args.venue):
        parser.error("--venue must be a two-digit code")
    if args.checkpoints.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("--checkpoints must be outside the checkout")
    if not 1 <= args.trials <= model._MAX_MOTION_BATCH:
        parser.error("--trials exceeds the single-batch limit")
    window = study.Window(**{key: getattr(args, key) for key in asdict(defaults)})
    geometry = json.loads(args.geometry.read_text()) if args.geometry else {}
    values = {key: value for key, value in geometry.items() if key != "source_url"}
    if geometry and (set(values) != {"lap_m", "straight_m", "bank_angle_deg"} or model._context(values) != values
                     or not isinstance(geometry.get("source_url"), str)):
        parser.error("--geometry requires validated lap_m, straight_m, bank_angle_deg and source_url")
    config = model.SimulationConfig(trials=args.trials, max_trials=args.trials)
    programs, rows = _load(args, window)
    part = defaultdict(list)
    for race in rows.values():
        part[window.assign(race.day)].append(race)
    fitted = study.fit_models(part["fit"], part["tune"])
    tuning = study.marker_scores(part["tune"], fitted)
    if not tuning["arms"] and not args.summary_only:
        parser.error("no tuning labels for the selected venue and dates")
    chosen = min(("A", "B"), key=lambda arm: tuning["arms"][arm]["log_loss"]) if tuning["arms"] else None
    report = dict(
        schema="GORICAL_OPENING_MARKER_STUDY_V1",
        operational_model_changed=False,
        scope="SECONDARY_DATE_LAG_REPLAY",
        venue=args.venue,
        window={key: value.isoformat() for key, value in asdict(window).items()},
        dataset=dict(ledger_sha256=_sha(args.ledger), program_sha256=_sha(args.programs),
                     supplement_sha256=[_sha(path) for path in args.results]),
        code=dict(model_version=model.MODEL_VERSION, numpy_version=np.__version__,
                  engine_sha256=_sha(model.__file__), replay_sha256=_sha(replay.__file__),
                  study_sha256=_sha(study.__file__), evaluator_sha256=_sha(__file__)),
        protocol=dict(temperatures=fitted.temperatures, marker_model_selected_on_tune=chosen,
                      selected_target="published_S_marker", calibration="tune_temperature_log_loss",
                      marker_hit_tie_policy="expected_hit_under_equal_likelihood_ties",
                      geometry=geometry, simulation=config.forecast_config(), seed="sha256_race_id_first_u64",
                      lag_days=replay.MIN_LAG_DAYS, rank_history="fit_period_only",
                      outcome_admission="source_census_scorable_and_consistent_local_ranks",
                      known_rider_id_only=True, target_unclocked_card_features=False,
                      target_roster="date_based_archival_starter_roster",
                      win_probabilities_not_bet_confidence=True),
        inventory=_inventory(programs, rows, window),
        marker_models=dict(tune=tuning, test=study.marker_scores(part["test"], fitted)),
        test_top3_conditions=study.top3_conditions(part["test"], part["fit"]),
    )
    if not args.summary_only:
        history = [(race.day, study.history_row(race)) for race in part["fit"] if race.sex == "male" and race.finish]
        basis = dict(dataset=report["dataset"], code=report["code"], window=report["window"],
                     protocol=report["protocol"], geometry=values, venue=args.venue)
        report["paired_simulation"] = _candidates(args, basis, part["test"], history, fitted, chosen, config)
    _atomic_json(args.output, report)


if __name__ == "__main__":
    main()
