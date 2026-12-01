"""Export private matched race accounts and extend the existing DT-R1 replay study."""

import argparse
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
import fcntl
import gzip
from hashlib import file_digest, sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from math import isfinite
import os
from pathlib import Path
import re
import tempfile
from time import monotonic
from urllib.parse import urlsplit

import numpy as np

from race_ai.keirin_note_view import _private_root
from scripts.keirin_race_history_analysis import MOVEMENT_FEATURES, RiderLeadOutcomes, RiderMovementHistory, analyze_race
from scripts.keirin_video_checkpoint_study import checked_json, is_digest, review_url
from scripts.keirin_video_replay_analysis import SCHEMA as REPLAY_SCHEMA
from scripts.keirin_video_sources import load_source_approval, target
from scripts.keirin_winticket_archive import _calendar
from scripts.keirin_winticket_result import SCHEMA as RESULT_SCHEMA


LEAD_FEATURES = ('history_recorded_back_lead_win_lift', 'history_reviewed_corner_lead_win_lift')
METHOD = {0: '逃', 1: '捲', 2: '差', 3: 'マ'}
REFRESH_FILES = ('dt-r1-replay-model.private.json', 'same-race-projections.private.jsonl', 'forecast-freeze.json',
                 'paired-previous-replay/same-race-projections.private.jsonl',
                 'paired-previous-replay/forecast-freeze.json')
MOVEMENT_INPUT_SCHEMA = 'KEIRIN_REVIEWED_MOVEMENT_INPUT_V1'
MOVEMENT_SOURCE_HOSTS = {'keirin.jp', 'www.keirin.jp', 'keirin.kdreams.jp', 'keirin.netkeiba.com',
                         'www.winticket.jp'}


def review_corners(base, facts, pins):
    corners = {}
    fields = (
        ('public-race-observations.json', 'races', 'readable_B_to_corner', None, 'corner_car', 'corner_second_car'),
        ('local-frame-recovery.json', 'reread_records', 'accepted_for_back_to_corner', 'accepted_phase',
         'corner', 'corner_second'),
        ('recovered-public-player-evaluation.json', 'visual_new', 'accepted_for_B_to_corner', 'visual',
         'corner_car', 'corner_second_car'),
    )
    for filename, collection, accepted, section, leader, second in fields:
        path = base.EVIDENCE / filename
        if base.file_sha(path) != pins[filename]:
            raise ValueError('reviewed corner source changed')
        for row in base.data(path)[collection]:
            if not row[accepted]:
                continue
            key = (row.get('race_id') or row['race']).replace('-', '')
            if key in facts:
                values = row if section is None else row[section]
                corners[key] = tuple(car for car in (values[leader], values.get(second)) if car is not None)
    oldest = base.data(base.REFERENCE / 'komatsushima-20240101-study-fact.private.json')
    corners[oldest['race']] = (oldest['visual']['corner_car'],)
    winticket = base.data(base.TRIAL / 'winticket-adjudicated-observation.private.json')
    corners[winticket['race_id'].replace('-', '')] = (winticket['visual_fourth_corner_car'],)
    if set(corners) != set(facts) or any(int(facts[key][1] == cars[0]) != facts[key][2]
                                       for key, cars in corners.items()):
        raise ValueError('reviewed fourth corner does not match the accepted B-to-corner facts')
    return corners


def add_winticket_review(facts, corners, pins, approved, state, path, digest):
    review = checked_json(path, digest)
    race, day = review['race_id'], review['race_date']
    url = review['winticket_result_page']
    target_row = dict(race_id=race, race_date=day, race_detail_url=url)
    key, _ = target(target_row, analysis_only=True)
    if (key in facts or not approved.covers(target_row)
            or approved.settled_replay_url not in (None, url)
            or review['authorization_receipt_sha256'] != approved.decision_sha256
            or review['source_media_retained'] is not False
            or review['availability'] != 'retrospective_after_event'
            or not review.get('independent_visual_readback')):
        raise ValueError('replay review is duplicate, outside scope or missing independent readback')
    reviewed_at = datetime.fromisoformat(review['observed_at'])
    if reviewed_at.utcoffset() is None or date.fromisoformat(day) > reviewed_at.date():
        raise ValueError('invalid replay review observation time')
    review_url(review['other_result_page'], key)
    replay = checked_json(state/'replay-analysis'/f'{race}.json', review['numeric_replay_sha256'])
    result = checked_json(state/'observed-results'/f'{race}.json', review['winticket_result_receipt_sha256'])
    if (replay['schema'] != REPLAY_SCHEMA or replay['status'] != 'NEEDS_INDEPENDENT_REVIEW'
            or replay['source_media_saved'] is not False or replay['eligible_for_training'] is not False
            or result['schema'] != RESULT_SCHEMA or result['status'] != 'RESULT_OBSERVED'
            or replay['race_id'] != race or result['race_id'] != race
            or replay['source_ref'] != url or result['source_url'] != url
            or replay['decision_sha256'] != approved.decision_sha256
            or result['decision_sha256'] != approved.decision_sha256):
        raise ValueError('replay and result receipts must bind to the same authorized race')
    riders = result['riders']
    ranks = {rider['finish_rank']: rider['car'] for rider in riders if rider['status'] == 'finished'}
    if len(ranks) != len(riders) or set(ranks) != set(range(1, len(riders) + 1)):
        raise ValueError('partial or tied result needs further review')
    back = review['visual_back_car']
    fourth = review['visual_fourth_corner_car']
    registration = next((rider['registration'] for rider in riders if rider['car'] == back), None)
    points = (*review['back_range_s'], *review['fourth_corner_range_s'])
    if (review['result_order'] != [ranks[rank] for rank in sorted(ranks)]
            or review['field_size'] != len(riders)
            or not (type(back) is int and back == review['published_back_car'] == result['recorded_b'])
            or not (type(fourth) is int and fourth in ranks.values())
            or registration is None or registration != review['registration_no']
            or len(points) != 4 or not all(type(second) in (int, float) and isfinite(second) for second in points)):
        raise ValueError('replay observation does not match the independently compared result and roster')
    start, end, bend_start, bend_end = points
    if not 0 < start <= end < bend_start <= bend_end < replay['duration_ms'] / 1000:
        raise ValueError('replay phase windows must be ordered within the observed video')
    facts[key] = (registration, back, int(back == fourth))
    corners[key] = (fourth,)
    pins[f'winticket-review-{race}'] = digest
    return key


def collect_review_requests(explicit, directory=None, fit_period=None):
    """Read immutable review requests, filtering a scheduled fit by race date."""
    requests = {pin: Path(path) for path, pin in explicit}
    if directory is not None:
        for path in sorted(_private_root(directory).glob('*.json')):
            if path.is_symlink() or not path.is_file() or not is_digest(path.stem):
                raise ValueError('review inbox requires regular SHA-256-named JSON files')
            requests[path.stem] = path
    if fit_period is None:
        return [(path, pin) for pin, path in requests.items()]
    first, last = map(date.fromisoformat, fit_period)
    return [(path, pin) for pin, path in requests.items()
            if first <= date.fromisoformat(checked_json(path, pin)['race_date']) <= last]


def new_training_reviews(pins, previous_pins):
    old = {name for name in previous_pins if name.startswith('winticket-review-')}
    if any(pins.get(name) != pin for name, pin in previous_pins.items()):
        raise ValueError('training refresh cannot drop or change a prior verified replay or its reference data')
    return tuple(sorted(name for name in pins.keys() - old if name.startswith('winticket-review-')))


def study_file_hashes(output):
    hashes = {}
    for name in REFRESH_FILES:
        path = output / name
        if path.is_symlink():
            raise ValueError('research output cannot be a symbolic link')
        with path.open('rb') as stream:
            hashes[name] = file_digest(stream, 'sha256').hexdigest()
    return hashes


def check_refresh(output, digest, outcome_pin):
    receipt = output / 'race-history-study-receipt.json'
    if receipt.is_symlink():
        raise ValueError('research receipt cannot be a symbolic link')
    saved = json.loads(receipt.read_bytes())
    if saved['refresh_manifest_sha256'] != digest or saved['outcomes_sha256'] != outcome_pin:
        raise ValueError('existing research receipt does not match the refresh inputs')
    if saved['study_files_sha256'] != study_file_hashes(output):
        raise ValueError('research output digest mismatch')


@contextmanager
def reserve_refresh(root, manifest, outcome_pin):
    """Serialize matching work and publish the research output after readback."""
    digest = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    root = _private_root(root)
    output = root / digest
    fd = os.open(root / f'{digest}.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('RACE_HISTORY_STUDY {"status":"REFRESH_ALREADY_RUNNING"}', flush=True)
            yield None, digest
            return
        if output.exists() or output.is_symlink():
            check_refresh(_private_root(output), digest, outcome_pin)
            print('RACE_HISTORY_STUDY {"status":"ALREADY_SCORED"}', flush=True)
            yield None, digest
            return

        attempts = _private_root(root / 'attempts')
        if sum(1 for _ in attempts.glob(f'{digest}.*')) >= 2:
            raise RuntimeError(f'training refresh stopped after two incomplete attempts for {digest}')
        work = Path(tempfile.mkdtemp(dir=attempts, prefix=f'{digest}.'))
        yield work, digest
        check_refresh(work, digest, outcome_pin)
        os.rename(work, output)


def indexed_reports(path, pin):
    content = path.read_bytes()
    if sha256(content).hexdigest() != pin:
        raise ValueError('tactical report input changed')
    rows = json.loads(content)
    keyed = {row['race_id'].replace('-', ''): row for row in rows if row['events']}
    if len(keyed) != sum(bool(row['events']) for row in rows):
        raise ValueError('duplicate tactical race reports')
    return keyed


def indexed_movement_reviews(directory, fit_period):
    """Join independently checked, immutable movement packets by archive race."""
    indexed, pins = {}, []
    first, last = fit_period

    def merge(target, updates):
        for key, value in updates.items():
            if target.setdefault(key, value) != value:
                raise ValueError('reviewed movement input has conflicting registrations or positions')

    for path, pin in collect_review_requests((), directory):
        packet = checked_json(path, pin)
        if packet.get('schema') != MOVEMENT_INPUT_SCHEMA or not isinstance(packet.get('races'), list):
            raise ValueError('reviewed movement input schema mismatch')
        contributes = False
        for row in packet['races']:
            race, day = row['race_id'], row['day']
            if not re.fullmatch(r'[0-9]{12}', race) or date.fromisoformat(day).strftime('%Y%m%d') != race[:8]:
                raise ValueError('reviewed movement race and date do not match')
            if not first <= day <= last:
                continue
            if not row['sources']:
                raise ValueError('reviewed movement requires pinned source evidence')
            for source in row['sources']:
                ref = urlsplit(source['url'])
                if (ref.scheme != 'https' or ref.netloc not in MOVEMENT_SOURCE_HOSTS or
                        not ref.path or ref.fragment or not is_digest(source['sha256'])):
                    raise ValueError('reviewed movement source is not a pinned race publication')
            target = indexed.setdefault(race, dict(race_id=race, day=day, registrations={}, positions={},
                                                   contacts=[], responses=[]))
            merge(target['registrations'], row['registrations'])
            for phase, positions in row['positions'].items():
                merge(target['positions'].setdefault(phase, {}), positions)
            for episodes in ('contacts', 'responses'):
                target[episodes].extend(row[episodes])
            contributes = True
        if contributes:
            pins.append(pin)
    return indexed, tuple(pins)


def extended_history(base, facts, corners, reports, stream, movement_reviews=None):
    class Extended(base.ReplayHistory):
        def __init__(self):
            super().__init__(facts)
            self.leads = RiderLeadOutcomes()
            self.movement = RiderMovementHistory() if movement_reviews is not None else None
            self.counts = Counter()
            self.by_year = {}
            self.seen = set()

        def transform(self, row):
            prior, support = super().transform(row)
            extra = np.asarray([self.leads.features(row['day'], rider.get('line_relationship_identity'))
                                for rider in row['riders']], dtype=float).reshape((-1, len(LEAD_FEATURES)))
            names, arrays = LEAD_FEATURES, [prior['features'], extra]
            version = '+earlier-recorded-lead-outcomes-v1'
            if self.movement is not None:
                names += MOVEMENT_FEATURES
                arrays.append(np.asarray(self.movement.features(row), dtype=float))
                version += '+reviewed-rider-movements-v1'
            result = base._bind_feature_input(dict(
                prior, features=np.column_stack(arrays), feature_names=tuple(prior['feature_names']) + names,
                feature_version=prior['feature_version'] + version,
            ))
            return result, max(support, int(np.count_nonzero(np.any(extra, axis=1))))

        def update_day(self, day, raw_cards, prepared, results):
            super().update_day(day, raw_cards, prepared, results)
            observations = []
            movement_accounts = []
            observe_movement = self.movement is not None and base.FIT_BOUNDS[0] <= day <= base.FIT_BOUNDS[1]
            counts = self.by_year.setdefault(day[:4], Counter())
            for raw, card, result in zip(raw_cards, prepared, results, strict=True):
                race = card['race_id']
                if race in self.seen:
                    raise ValueError('duplicate archived card')
                self.seen.add(race)
                people = {r['car']: base._card_name(r, raw['source']) for r in raw['riders']}
                names = {car: name for car, (name, _) in people.items()}
                ids = {r['car']: r.get('line_relationship_identity') for r in card['riders']}
                numeric = result.get('archive_personal_result', {})
                b_car = numeric.get('b_car')
                video = self.states.get(race) == 'accepted'
                refs = {}
                for car, (name, area) in people.items():
                    possible = self.directory.get((base.normalized(name), base.normalized(area)), set())
                    if len(possible) == 1:
                        refs[car] = next(iter(possible))
                repeated = Counter(refs.values())
                refs = {car: reg for car, reg in refs.items() if repeated[reg] == 1}
                reg, visual_back, _ = facts[race] if video else (None, None, None)
                report = reports.get(race)
                options = dict(registered={visual_back: reg} if video else {},
                               recorded_s=numeric.get('s_car'), recorded_b=b_car,
                               visual_back=visual_back, corner_pair=corners[race] if video else (),
                               deciding_method=METHOD.get(numeric.get('winner_tactic')))
                if report is not None:
                    if (report['day'] != day or report['race_number'] != int(race[-2:])
                            or report['matching_full_names'] < 1):
                        counts['tactical_report_not_bound'] += 1
                        report = None
                    else:
                        report = dict(report, race_id=race)
                try:
                    analysis = analyze_race(card, result, names, report=report, **options)
                except ValueError as exc:
                    if str(exc) == 'RACE_REPORT_ROSTER':
                        counts['tactical_report_not_bound'] += 1
                        analysis = analyze_race(card, result, names, **options)
                    elif str(exc) in ('RACE_CARD_ROSTER', 'RACE_RESULT_ROSTER', 'RACE_FINISH_RANK'):
                        counts[str(exc)] += 1
                        base.output_line(stream, dict(race_id=race, race_date=day, result_state='archive_held',
                                                       hold_reason=str(exc)))
                        continue
                    else:
                        raise
                counts[analysis['result_state']] += 1
                counts['starter_slots'] += len(analysis['riders'])
                for rider in analysis['riders']:
                    rider['registration_reference'] = refs.get(rider['car'])
                    counts['identified_earlier_starter_slots'] += bool(rider['started'] and ids.get(rider['car']))
                    counts['confirmed_start_slots'] += rider['started'] is True
                    counts['registry_reference_starts'] += bool(rider['started'] and rider['registration_reference'])
                    counts['reviewed_registration_starts'] += bool(rider['started'] and rider['registration'])
                counts['reported_winner_tactic'] += analysis['deciding_method'] is not None
                counts['reported_tactical_races'] += bool(analysis['report_actions'])
                counts['reported_tactical_events'] += len(analysis['report_actions'])
                counts['official_back_marker'] += b_car is not None
                counts['reviewed_video_bound'] += video
                counts['full_order_observed'] += analysis['checkpoints']['GOAL']['state'] == 'observed'
                counts['full_order_conflict'] += analysis['checkpoints']['GOAL']['state'] == 'conflicting'
                analysis['recorded_result_source_sha256'] = numeric.get('source_sha256')
                base.output_line(stream, analysis)
                if observe_movement:
                    movement_accounts.append((analysis, ids, movement_reviews.get(race)))
                if (len(analysis['winners']) == 1 and analysis['result_state'] != 'cancelled'
                        and analysis['checkpoints']['GOAL']['state'] != 'conflicting'):
                    observations.append((ids.get(b_car), ids.get(corners[race][0]) if video else None,
                                         ids.get(analysis['winners'][0])))
            self.leads.update_day(day, observations)
            if observe_movement:
                self.movement.update_day(day, movement_accounts)
            self.counts[day[:4]] += len(raw_cards)

    return Extended()


def run_existing_fit(base, replay, required_reviews=()):
    base.audit_sources()
    base.verified_histories()
    context = (base.FeatureBuilder(), base.LineRelationshipHistory(), base.ArchiveRiderProfile(),
               base.read_lineups(), base.ProfileSources())
    models = base.fit(context, replay)
    if required_reviews and not any(replay.states.get(race) == 'accepted' for race in required_reviews):
        raise ValueError('no newly reviewed replay matched the archived training roster')
    if replay.movement is not None and not any(part['admitted_movement_races']
                                               for part in replay.movement.counts.values()):
        raise ValueError('no reviewed movement matched the archived training roster')
    return base.freeze(context, replay, models)


def export_existing_history(base, replay):
    base.audit_sources()
    base.verified_histories()
    primary = base.read_lineups()
    release = base.read_lineup_release(base.PREVIOUS / 'public-release.db')
    sources = base.ProfileSources()

    def export(batches):
        for day, raw, cards, previous in batches:
            actual = base.observed_labels(cards, previous)
            sources.attach(day, raw, actual)
            replay.update_day(day, raw, cards, actual)

    for year in (2024, 2025):
        export(base.frames(base.annual_stream('cards', year), base.annual_stream('history', year), primary, release))
    for directory, label, _ in base.WINDOWS:
        export(base.frames(base.lines(directory / f'cards-2026-{label}.jsonl'),
                           base.lines(directory / f'history-2026-{label}.jsonl'), primary))


def compare_previous(base, projections, previous, *, pair_name='paired-185-187'):
    readback = base.data(previous / 'forecast-freeze.json')
    prior = previous / 'same-race-projections.private.jsonl'
    if base.file_sha(prior) != readback['sha256']:
        raise ValueError('existing DT-R1 projections changed')
    trial = base.TRIAL
    pair_dir = trial / pair_name
    pair_dir.mkdir(mode=0o700)
    path = pair_dir / 'same-race-projections.private.jsonl'
    with path.open('x', encoding='utf-8') as dest:
        for old, new in zip(base.lines(prior), base.lines(projections), strict=True):
            if any(old[key] != new[key] for key in ('race_id', 'date', 'rider_count')):
                raise ValueError('forecast cohorts differ')
            if (old['preds'] is None) != (new['preds'] is None):
                raise ValueError('forecast readiness differs')
            if old['preds'] is not None:
                if old['preds']['reference'] != new['preds']['reference']:
                    raise ValueError('common control forecast differs')
                new['preds']['reference'] = old['preds']['replay']
            base.output_line(dest, new)
        dest.flush()
        os.fsync(dest.fileno())
    base.write_private_json(pair_dir / 'forecast-freeze.json', dict(sha256=base.file_sha(path), saved_at=base.now()))
    base.TRIAL = pair_dir
    try:
        return base.score(path)
    finally:
        base.TRIAL = trial


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous-study', type=Path, required=True)
    outputs = parser.add_mutually_exclusive_group(required=True)
    outputs.add_argument('--output', type=Path)
    outputs.add_argument('--refresh-root', type=Path, help='refit and score once for each new set of reviewed training races')
    parser.add_argument('--technical-reports', type=Path, required=True)
    parser.add_argument('--technical-reports-sha256', required=True)
    parser.add_argument('--calendar', type=Path, required=True)
    parser.add_argument('--compare-to', type=Path, help='use the frozen projections from a prior extension')
    parser.add_argument('--winticket-state', type=Path)
    parser.add_argument('--winticket-approval', type=Path)
    parser.add_argument('--reviewed-winticket-replay', nargs=2, action='append', metavar=('PATH', 'SHA256'))
    parser.add_argument('--reviewed-winticket-dir', type=Path, help='private inbox of independently reviewed SHA-256.json files')
    parser.add_argument('--reviewed-movement-dir', type=Path, help='private inbox of reviewed race movements in SHA-256.json files')
    parser.add_argument('--ledger-only', action='store_true', help='export accounts without refitting model weights')
    args = parser.parse_args(argv)
    if (args.reviewed_winticket_replay or args.reviewed_winticket_dir) and not (args.winticket_state and args.winticket_approval):
        parser.error('reviewed WINTICKET replay requires the existing archive state and source approval')
    if args.refresh_root and (not args.reviewed_winticket_dir or not args.compare_to or args.ledger_only):
        parser.error('a refresh requires a review inbox and frozen comparison and must fit a model')
    os.umask(0o077)
    os.environ['dt_trial_dir'] = str(args.previous_study.resolve())
    os.environ['dt_evidence_repo'] = str(Path(__file__).resolve().parents[1])
    spec = spec_from_file_location('existing_dt_r1_replay', args.previous_study / 'replay_feature_fit.py')
    base = module_from_spec(spec)
    spec.loader.exec_module(base)
    started = monotonic()
    facts, pins = base.load_facts()
    corners = review_corners(base, facts, pins)
    movement_reviews, movement_pins = indexed_movement_reviews(args.reviewed_movement_dir, base.FIT_BOUNDS)
    requests = collect_review_requests(args.reviewed_winticket_replay or (), args.reviewed_winticket_dir,
                                       base.FIT_BOUNDS if args.refresh_root else None)
    reviews = set()
    if requests:
        approved = load_source_approval(args.winticket_approval, continuous=False, analysis_only=True)
        for path, digest in requests:
            reviews.add(add_winticket_review(facts, corners, pins, approved, args.winticket_state, path, digest))

    calendar = args.calendar.read_bytes()
    calendar_pin = sha256(calendar).hexdigest()
    comparison = args.compare_to or args.previous_study
    work = nullcontext((args.output, None))
    required_reviews = ()
    if args.refresh_root:
        previous_receipt = base.data(comparison / 'race-history-study-receipt.json')
        new_reviews = new_training_reviews(pins, previous_receipt['reviewed_fact_sha256s'])
        previous_movement = set(previous_receipt.get('reviewed_movement_sha256s', ()))
        if not previous_movement <= set(movement_pins):
            raise ValueError('training refresh cannot drop a verified movement packet')
        new_movement = bool(set(movement_pins) - previous_movement)
        if not new_reviews and not new_movement:
            print('RACE_HISTORY_STUDY {"status":"NO_NEW_VERIFIED_TRAINING_REPLAY"}', flush=True)
            return
        if not new_movement:
            required_reviews = tuple(name.removeprefix('winticket-review-').replace('-', '') for name in new_reviews)
        old_model = base.data(comparison / 'fit-readback.json')
        old_forecasts = base.data(comparison / 'forecast-freeze.json')['sha256']
        if (base.file_sha(comparison / 'dt-r1-replay-model.private.json') != old_model['candidate_model_file_sha256']
                or base.file_sha(comparison / 'same-race-projections.private.jsonl') != old_forecasts):
            raise ValueError('frozen reference research model or forecasts changed')
        outcome_directory, label, _ = base.WINDOWS[-1]
        outcome_pin = base.file_sha(outcome_directory / f'outcomes-2026-{label}.jsonl')
        manifest = dict(reviewed=pins, reviewed_movement_sha256s=movement_pins,
                        calendar_sha256=calendar_pin, reports_sha256=args.technical_reports_sha256,
                        previous_model=old_model['candidate_model'], previous_forecasts=old_forecasts,
                        outcomes_sha256=outcome_pin,
                        fitter=base.file_sha(args.previous_study / 'replay_feature_fit.py'),
                        integration_sha256=base.file_sha(Path(__file__)),
                        observation_sha256=base.file_sha(Path(__file__).with_name('keirin_race_history_analysis.py')))
        work = reserve_refresh(args.refresh_root, manifest, outcome_pin)

    scope = _calendar(calendar, date(2024, 1, 1), date(2026, 11, 28))
    reports = indexed_reports(args.technical_reports, args.technical_reports_sha256)
    if args.output:
        args.output.mkdir(mode=0o700)
    with work as (output, refresh_pin):
        if output is None:
            return
        base.TRIAL = output.resolve()
        published_path = base.TRIAL / 'race-accounts.private.jsonl.gz'
        with tempfile.NamedTemporaryFile(dir=base.TRIAL, prefix='accounts-', delete=False) as raw_out:
            temporary = Path(raw_out.name)
        try:
            with gzip.open(temporary, 'wt', encoding='utf-8', compresslevel=3) as stream:
                replay = extended_history(base, facts, corners, reports, stream,
                                          movement_reviews if movement_pins else None)
                if args.ledger_only:
                    export_existing_history(base, replay)
                else:
                    projections = run_existing_fit(base, replay, required_reviews)
                missing = Counter()
                for day, entries in sorted(scope.items()):
                    for race, cancelled in sorted(entries.items()):
                        compact = race.replace('-', '')
                        if compact not in replay.seen:
                            state = 'cancelled' if cancelled else 'not_in_existing_model_archive'
                            missing[state] += 1
                            base.output_line(stream, dict(race_id=compact, race_date=day.isoformat(), result_state=state))
            os.replace(temporary, published_path)
        finally:
            temporary.unlink(missing_ok=True)
        with gzip.open(published_path, 'rt', encoding='utf-8') as completed:
            exported = sum(1 for _ in completed)
        if exported != len(replay.seen) + sum(missing.values()):
            raise ValueError('private race account readback mismatch')
        finished = dict(
            started_in_scope='2024-01-01', archive_last_day=replay.last_day, finished_at=base.now(),
            elapsed_seconds=round(monotonic() - started, 3),
            calendar_sha256=calendar_pin, reviewed_fact_sha256s=pins,
            technical_report_sha256=args.technical_reports_sha256,
            ledger=dict(exported=exported, sha256=base.file_sha(published_path), present_by_year=replay.counts,
                        evidence_by_year=replay.by_year, missing_calendar_rows=missing),
            lead_history=dict(zip(LEAD_FEATURES, replay.leads.counts(), strict=True)),
            lead_feature_names=LEAD_FEATURES, production_promoted=False, prospective_pairs=0,
        )
        if not args.ledger_only:
            pair_name = 'paired-previous-replay' if args.compare_to else 'paired-185-187'
            metrics, scored_outcomes = compare_previous(base, projections, comparison, pair_name=pair_name)
            finished.update(fit=base.data(base.TRIAL / 'fit-readback.json'), metrics=metrics,
                            paired_against_previous_replay_model=base.data(comparison / 'fit-readback.json')['candidate_model'],
                            outcomes_sha256=scored_outcomes)
        if reviews:
            finished['added_reviewed_winticket_replays'] = {key: replay.states.get(key, 'not_in_existing_model_archive')
                                                          for key in sorted(reviews)}
            if not args.ledger_only:
                available = sum(key[:4] in ('2024', '2025') and replay.states.get(key) == 'accepted' for key in reviews)
                finished['fit']['direct_winticket_fact_races'] += available
        if movement_pins:
            finished.update(reviewed_movement_sha256s=movement_pins, movement_feature_names=MOVEMENT_FEATURES,
                            movement_counts_by_year=replay.movement.counts)
        if refresh_pin:
            finished.update(refresh_manifest_sha256=refresh_pin, study_files_sha256=study_file_hashes(base.TRIAL))
        base.write_private_json(base.TRIAL / 'race-history-study-receipt.json', finished)
    print('RACE_HISTORY_STUDY', json.dumps({'exported': exported, 'archived': replay.counts,
                                          'model_fit': not args.ledger_only}, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
