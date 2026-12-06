"""Fit uncertainty on earlier official results and score a separately frozen day."""

from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
import json
from statistics import mean

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import LOOKBACK_DAYS, OfficialHistory
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from .certified_rider_learning import _attach_truth
from .model import MODEL_VERSION, RIDER_UNCERTAINTY_SCHEMA, RIDER_UNCERTAINTY_VERSION, SimulationConfig, predict
from .official import T15, _source_bundle
from .replay import race_metrics, seed_for
from .rider_training_admission import _registered_training_scope
from .venue_affinity import _score, _summary


SCHEMA = 'GORICAL_OFFICIAL_RIDER_UNCERTAINTY_REPLAY_V1'
_REGISTRATION = 'docs/evidence/gorical-611/official-rider-uncertainty-registration-20261206.json'
_PIN = '20a960e6acdfefadd8d48fc7046201db887cdc7e'
_PRIOR_PIN = 'f46162b5c22cfd063288aedf1d0c441bcddafce1'
_DAYS = tuple(f'2026-11-{day}' for day in range(21, 28))
_HOLDOUT = _DAYS[-1]
_FIT_BEFORE = clock('2026-11-27T00:00:00+09:00')
_RESULT_BEFORE = clock('2026-11-28T00:00:00+09:00')
_MIN_FIT, _MIN_HOLDOUT = 60, 20
_MIN_GROUP_RACES, _MIN_GROUP_STARTS = 10, 40
_CONTROL = (1., 1.)
_PROFILES = dict(global_fit=(_CONTROL, (.75, .75), (1.25, 1.25)),
                 support_fit=(_CONTROL, (.75, 1.), (1.25, 1.), (1., .75), (1., 1.25)))


def _before(revisions, boundary):
    return [row for row in revisions if clock(row['observed_at']) < boundary]


def _registration(repo, pin):
    plan = json.loads((repo / _REGISTRATION).read_bytes())
    registration = checked_sha(plan.pop('registration_sha256'))
    prior, prior_sha = _registered_training_scope(repo, _PRIOR_PIN)
    if (pin != _PIN or plan['archive_commit'] != pin or plan['schema'] != SCHEMA or digest(plan) != registration
            or plan['prior_admission_scope_sha256'] != prior_sha or tuple(plan['days']) != _DAYS
            or plan['holdout_day'] != _HOLDOUT or clock(plan['fit_results_before']) != _FIT_BEFORE
            or clock(plan['evaluation_results_before']) != _RESULT_BEFORE
            or plan['fit_objective'] != 'ORDERED_TRIFECTA_LOG_LOSS' or plan['history_days'] != LOOKBACK_DAYS
            or plan['trials'] != SimulationConfig().trials
            or plan['fit_minimum_pairs'] != _MIN_FIT or plan['holdout_minimum_pairs'] != _MIN_HOLDOUT
            or plan['fit_minimum_group_races'] != _MIN_GROUP_RACES or plan['fit_minimum_group_starts'] != _MIN_GROUP_STARTS
            or {name: tuple(map(tuple, rows)) for name, rows in plan['profiles'].items()} != _PROFILES):
        raise ValueError('GORICAL_RIDER_UNCERTAINTY_REGISTRATION')
    return plan, registration, prior['days']


def _targets(store, expected, excluded):
    raw = archive.read_blob_bytes(store.repo, store.head, store.path, max_bytes=records.MAX_INDEX_BYTES)
    if raw is None or sha256(raw).hexdigest() != expected['index_sha256']:
        raise ValueError('GORICAL_RIDER_UNCERTAINTY_INDEX')
    originals, results = store.index['originals'], store.index['results']
    indexed = {rid: _before(results[rid], _RESULT_BEFORE) for rid in sorted(originals.keys() & results.keys())}
    indexed = {rid: revisions for rid, revisions in indexed.items() if revisions}
    selected = {rid: revisions for rid, revisions in indexed.items() if digest(rid) not in excluded}
    binding = [[rid, originals[rid]['evidence_sha256'], [row['evidence_sha256'] for row in revisions]]
               for rid, revisions in selected.items()]
    if (len(indexed) != expected['indexed_result_slots'] or len(indexed) - len(selected) != len(excluded)
            or len(excluded) != expected['preserved_excluded'] or len(selected) != expected['registered']
            or digest(binding) != expected['input_set_sha256']):
        raise ValueError('GORICAL_RIDER_UNCERTAINTY_EXACT_SCOPE')
    return selected


def _forecast_day(store, selected, profiles, reader, private_pem, client, packet_cache, venues, held_races):
    originals = store.index['originals']
    counts = Counter(registered=len(selected), original_clock_held=0, discipline_held=0, source_held=0,
                     prior_exclusions_filtered=0, predicted=0, label_clock_held=0, result_held=0, paired=0)
    records.prefetch_original_sources(store, selected)
    cases, commitments = [], []
    config = SimulationConfig()
    for rid in selected:
        original = originals[rid]
        as_of = clock(original['cutoff_at']) - T15
        if clock(original['observed_at']) > as_of:
            counts['original_clock_held'] += 1
            continue
        try:
            source = _source_bundle(store, rid, private_pem=private_pem, client=client, cache=packet_cache,
                                    reader=reader, venues=venues, at=as_of.isoformat())
            if source.card['race_id'] != rid or clock(source.card['inputs_as_of']) != as_of:
                raise ValueError('GORICAL_RIDER_UNCERTAINTY_SOURCE_CLOCK')
            race_class = source.comparison_args['target']['race_class']
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (KeyError, TypeError, ValueError):
            counts['source_held'] += 1
            continue
        if race_class not in {'S', 'A12', 'A3'}:
            counts['discipline_held'] += 1
            continue
        history = [row for row in source.history if digest(row['race_id']) not in held_races]
        counts['prior_exclusions_filtered'] += len(source.history) - len(history)
        forecasts = {}
        for profile in profiles:
            options = {} if profile == _CONTROL else {'_history_uncertainty_scales': profile}
            forecast = predict(source.card, history, seed=seed_for(rid), config=config, **options)
            schema = 'RACE_AI_GORICAL_DISTRIBUTION_V1' if profile == _CONTROL else RIDER_UNCERTAINTY_SCHEMA
            expected = config.forecast_config()
            if profile != _CONTROL:
                expected['history_uncertainty_scales'] = dict(without_history=profile[0], with_history=profile[1])
            if (forecast['model_version'] != (MODEL_VERSION if profile == _CONTROL else RIDER_UNCERTAINTY_VERSION)
                    or forecast['schema'] != schema or forecast['config'] != expected
                    or forecast['race_id'] != rid or forecast['seed'] != seed_for(rid)
                    or clock(forecast['inputs_as_of']) != as_of or clock(forecast['cutoff_at']) != as_of + T15
                    or forecast['simulation']['trials'] != config.trials):
                raise ValueError('GORICAL_RIDER_UNCERTAINTY_FORECAST_BINDING')
            forecasts[profile] = forecast
        if len({row['training_sha256'] for row in forecasts.values()}) != 1:
            raise ValueError('GORICAL_RIDER_UNCERTAINTY_PAIRED_HISTORY')
        counts['predicted'] += 1
        commitments.append([rid, source.comparison_proof, [
            [profile, forecast['input_sha256'], digest(forecast['trifecta'])]
            for profile, forecast in forecasts.items()
        ]])
        cases.append((rid, source.card, forecasts))
    return cases, counts, digest(commitments)


def _paired_results(store, reader, cases, selected, counts, boundary):
    ending = boundary - timedelta(microseconds=1)
    eligible = {rid: _before(selected[rid], boundary) for rid, _, _ in cases}
    reader._prefetch([(store, store.index['originals'][rid], rows) for rid, rows in eligible.items() if rows], ending)
    for rid, card, forecasts in cases:
        revisions = eligible[rid]
        if not revisions:
            counts['label_clock_held'] += 1
            continue
        try:
            finish, revision = _attach_truth(store, reader, rid, card, ending, revisions=revisions)
        except (archive.GitCipherArchiveError, OSError):
            raise
        except (KeyError, TypeError, ValueError):
            counts['result_held'] += 1
            continue
        counts['paired'] += 1
        yield rid, forecasts, finish, revision


def _support(forecast):
    return {car: int(bool(state['observations'])) for car, state in forecast['rider_state'].items()}


def _choose_profiles(losses, support):
    choice = {}
    for name, profiles in _PROFILES.items():
        candidates = [pair for pair in profiles if name == 'global_fit' or all(
            factor == 1. or (support.get((group, 'races'), 0) >= _MIN_GROUP_RACES
                             and support.get((group, 'starts'), 0) >= _MIN_GROUP_STARTS)
            for group, factor in enumerate(pair))]
        choice[name] = min(candidates, key=lambda pair: (losses[pair], sum(abs(x - 1.) for x in pair), pair))
    return choice


def _group_summary(rows):
    result = {}
    for group, pairs in rows.items():
        buckets = defaultdict(list)
        for probability, actual in pairs:
            buckets[min(int(probability * 10), 9)].append(probability - actual)
        result[group] = dict(starts=len(pairs),
                             brier=mean((probability - actual) ** 2 for probability, actual in pairs),
                             ece_10_equal_width=sum(abs(sum(bucket)) for bucket in buckets.values()) / len(pairs))
    return result


def _directions(current, candidate):
    def direction(field):
        before, after = current[field], candidate[field]
        if after > before:
            return 'HIGHER'
        return 'LOWER' if after < before else 'EQUAL'

    return {key: direction(key) for key in ('hit1', 'hit4', 'log_loss', 'brier', 'ece_10_equal_width')}


def run_rider_uncertainty_replay(repo, pin, private_pem):
    plan, registration, prior_days = _registration(repo, pin)
    if not private_pem:
        raise ValueError('GORICAL_RIDER_UNCERTAINTY_REQUIRES_KEY')
    records.fetch_partial_head(repo, with_ancestry=True)
    stores = {day: records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True) for day in _DAYS}
    root_reader = OfficialHistory(stores[_DAYS[0]], private_pem, include_back=True, preselect_by_verified_roster=True)
    readers = {day: root_reader.for_day(store) for day, store in stores.items()}
    selected = {day: _targets(store, plan['days'][day],
                              set(prior_days.get(day, {}).get('excluded_race_id_sha256', [])))
                for day, store in stores.items()}
    held_races = {value for day in prior_days.values() for value in day['excluded_race_id_sha256']}
    client, packet_cache, venues = GitHubEvidenceClient(), {}, VenueStore.load()

    def forecast(day, profiles):
        return _forecast_day(stores[day], selected[day], profiles, readers[day], private_pem,
                             client, packet_cache, venues, held_races)

    fit_profiles = tuple(dict.fromkeys(pair for profiles in _PROFILES.values() for pair in profiles))
    fit = {day: forecast(day, fit_profiles) for day in _DAYS[:-1]}
    counts = {day: values[1] for day, values in fit.items()}
    losses, fit_receipts, group_counts = {profile: [] for profile in fit_profiles}, [], Counter()
    for day, (cases, daily, _) in fit.items():
        for rid, laws, finish, revision in _paired_results(stores[day], readers[day], cases, selected[day],
                                                            daily, _FIT_BEFORE):
            for profile, law in laws.items():
                losses[profile].append(race_metrics(law['trifecta'], finish[:3])['log_loss'])
            support = Counter(_support(laws[_CONTROL]).values())
            for group, starts in support.items():
                group_counts.update({(group, 'starts'): starts, (group, 'races'): 1})
            fit_receipts.append([day, rid, revision, laws[_CONTROL]['training_sha256']])
    scores = {profile: mean(rows) for profile, rows in losses.items()} if fit_receipts else {}
    fitted = len(fit_receipts) >= _MIN_FIT
    profiles = _choose_profiles(scores, group_counts) if fitted else dict.fromkeys(_PROFILES, _CONTROL)
    fit_metrics = dict(
        chosen={name: list(pair) for name, pair in profiles.items()},
        log_loss=[dict(profile=list(pair), mean_log_loss=loss) for pair, loss in scores.items()],
    )
    fit_ref = digest(dict(metrics=fit_metrics, fit_inputs={day: row[2] for day, row in fit.items()},
                          fit_labels=fit_receipts))

    arms = dict(current=_CONTROL, **profiles)
    hold_cases, counts[_HOLDOUT], hold_input = forecast(_HOLDOUT, tuple(dict.fromkeys(arms.values())))
    # The held-day laws and the chosen fit are committed before opening its outcomes.
    hold_ref = digest(dict(fit_sha256=fit_ref, hold_input_sha256=hold_input))
    hold_scores, group_scores, outcomes = defaultdict(list), defaultdict(lambda: defaultdict(list)), []
    changed = dict.fromkeys(_PROFILES, 0)
    for rid, laws, finish, revision in _paired_results(stores[_HOLDOUT], readers[_HOLDOUT], hold_cases,
                                                        selected[_HOLDOUT], counts[_HOLDOUT], _RESULT_BEFORE):
        current = laws[_CONTROL]
        support, actual = _support(current), set(map(str, finish[:3]))
        for name, profile in arms.items():
            law = laws[profile]
            hold_scores[name].append(_score(law, finish))
            if name in changed and law['trifecta'] != current['trifecta']:
                changed[name] += 1
            for car, rating in law['marginals'].items():
                group = 'with_history' if support[car] else 'without_history'
                group_scores[name][group].append((rating['top3'], int(car in actual)))
        outcomes.append([rid, revision])
    state = ('HOLD_INSUFFICIENT_FIT' if not fitted else
             'HOLD_INSUFFICIENT_HOLDOUT' if len(outcomes) < _MIN_HOLDOUT else 'RETROSPECTIVE_EVALUATED')
    summary = {arm: _summary(rows) for arm, rows in hold_scores.items()}
    directions = ({name: _directions(summary['current']['trifecta'], summary[name]['trifecta']) for name in profiles}
                  if state == 'RETROSPECTIVE_EVALUATED' else {})
    groups = {name: {key: group_counts[(group, key)] for key in ('starts', 'races')}
              for group, name in enumerate(('without_history', 'with_history'))}
    report = dict(schema=SCHEMA, day=_HOLDOUT, state=state, archive_commit=pin,
                  registration_sha256=registration, fit_results_before=plan['fit_results_before'],
                  evaluation_results_before=plan['evaluation_results_before'], model_version=MODEL_VERSION,
                  days={day: dict(values) for day, values in counts.items()}, fit_pairs=len(fit_receipts),
                  fit_groups=groups, holdout_pairs=len(outcomes), holdout_changed_distributions=changed,
                  holdout_metric_directions=directions,
                  fit_sha256=fit_ref, frozen_holdout_sha256=hold_ref, holdout_outcomes_sha256=digest(outcomes),
                  independent_future_races=0, production_model_changed=False)
    metrics = dict(report=report, fit=fit_metrics, holdout=summary,
                   holdout_group_top3={name: _group_summary(rows) for name, rows in group_scores.items()})
    return report, metrics
