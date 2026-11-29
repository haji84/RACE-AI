"""Development-only B form residual on prior time-attested official race inputs."""

from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

from race_ai import keirin_official_nationwide_records as records
from scripts import keirin_dt_r1_future_settle as settlement
from scripts import keirin_dt_r1_future_shadow as shadow

from .boosted_first_study import _joint
from .history_mix_study import METRICS, RANK_METRICS, _score
from .official_back_residual import BETA_BOUNDS, RIDGE, adjust_joint, fit_coefficient
from .official_history import OfficialHistory
from .official_holdout_study import HoldoutError, _need, _prefetch_targets
from .official_tactics_input_audit import _back_form
from .policy import clock, digest
from .venues import VenueStore


SOURCE_PIN = '02cebfa4fb53c5be7c763c5db770d5abe869bf67'
TRAIN_DAY = '2026-11-27'
DEVELOPMENT_DAY = '2026-11-28'
TRAIN_LABEL_CUTOFF = '2026-11-28T00:00:00+09:00'
ARMS = ('frozen', 'b_residual')


def _day_receipt(cases, input_holds, registered, outcomes, result_holds):
    _need(set(outcomes) <= set(cases) and len(cases) + sum(input_holds.values()) == registered and
          len(outcomes) + sum(result_holds.values()) == len(cases), 'BACK_TRAINING_COHORT_PARTITION')
    return dict(registered_races=registered, matched_t15_inputs=len(cases),
                source_holds=dict(input_holds), result_holds=dict(result_holds),
                matched_races_with_b_history=sum(any(row['observed_starts'] for row in case['back_form'].values())
                                                 for case in cases.values()))


def _training_result_ids(store, ids):
    admitted, held = [], 0
    for rid in ids:
        versions = store.index['results'].get(rid)
        if versions and clock(versions[-1]['observed_at']) > clock(TRAIN_LABEL_CUTOFF):
            held += 1
        else:
            admitted.append(rid)
    return admitted, held


def compare(inputs, results, *, frozen_model_sha, source_pin):
    """Fit on the earlier day and finish each development prediction before its outcome is accessed."""
    fit_rows, fit_holds, fit_registered = inputs(TRAIN_DAY)
    fit_truth, fit_result_holds = results(TRAIN_DAY, tuple(fit_rows))
    training = _day_receipt(fit_rows, fit_holds, fit_registered, fit_truth, fit_result_holds)
    training.update(used_races=len(fit_truth), usable_races_with_b_history=sum(
        any(row['observed_starts'] for row in fit_rows[rid]['back_form'].values()) for rid in fit_truth))
    coefficient = fit_coefficient([dict(fit_rows[rid], winner=truth[0]) for rid, truth in fit_truth.items()],
                                  before=DEVELOPMENT_DAY)
    model = dict(schema='DT_R1_OFFICIAL_PRIOR_B_WINNER_RESIDUAL_V1',
                 base_model_sha256=frozen_model_sha, source_archive_commit=source_pin,
                 training_day=TRAIN_DAY, training_label_cutoff=TRAIN_LABEL_CUTOFF, ridge=RIDGE,
                 beta_bounds=list(BETA_BOUNDS), coefficient=coefficient)
    dev_rows, dev_holds, dev_registered = inputs(DEVELOPMENT_DAY)
    predictions = {rid: dict(frozen=case['joint'],
                             b_residual=adjust_joint(case['joint'], case['back_form'], coefficient))
                   for rid, case in dev_rows.items()}
    dev_truth, dev_result_holds = results(DEVELOPMENT_DAY, tuple(predictions))
    development = _day_receipt(dev_rows, dev_holds, dev_registered, dev_truth, dev_result_holds)
    n = len(dev_truth)
    _need(n > 0, 'BACK_DEV_NO_SCORABLE_PAIR')
    scores = {arm: Counter() for arm in ARMS}
    discordance = {key: Counter() for key in ('tri1', 'ex1')}
    for rid, truth in dev_truth.items():
        paired = {arm: _score(predictions[rid][arm], truth) for arm in ARMS}
        for arm in ARMS:
            scores[arm].update(paired[arm])
        for key, counts in discordance.items():
            difference = paired['b_residual'][key] - paired['frozen'][key]
            counts.update(gained=int(difference == 1), lost=int(difference == -1))
    development.update(common_scored_races=n,
        one_point_difference={key: dict(gained=counts['gained'], lost=counts['lost'],
            difference=(counts['gained'] - counts['lost']) / n,
            interval95=settlement._difference_ci(counts['gained'], counts['lost'], n))
            for key, counts in discordance.items()},
        **{arm: {key: scores[arm][key] if key in RANK_METRICS else scores[arm][key] / n for key in METRICS}
           for arm in ARMS})
    selected, baseline = development['b_residual'], development['frozen']
    return dict(schema='DT_R1_OFFICIAL_PRIOR_B_TRAINING_STUDY_V1', state='DT_R1_OFFICIAL_PRIOR_B_STUDY_SCORED',
                scope='REUSED_OFFICIAL_DEVELOPMENT_T15_REPLAY', source_archive_commit=source_pin,
                frozen_model_sha256=frozen_model_sha, candidate_sha256=digest(model),
                ridge=RIDGE, beta_bounds=list(BETA_BOUNDS),
                training_day=TRAIN_DAY, training_label_cutoff=TRAIN_LABEL_CUTOFF,
                development_day=DEVELOPMENT_DAY, training=training, development=development,
                continuation_condition=(selected['tri1'] > baseline['tri1'] and selected['ex1'] >= baseline['ex1']
                                        and selected['tri_log_loss'] <= baseline['tri_log_loss']),
                target_input_clock='OFFICIAL_CUTOFF_MINUS_15_MINUTES', prospectively_sealed=False,
                independent_future_verified=False, provider_source_requests=0, state_writes=0, production_promoted=False)


def replay_official(work, *, private, trained, client, now, progress=None):
    """Read authentic prior-day inputs and official truth from the same immutable encrypted index."""
    return replay_with_form(work, private=private, trained=trained, client=client, now=now,
                            progress=progress, form=_back_projection, measure=compare, include_back=True)


def _back_projection(row, history_records):
    cars = (r['car'] for r in row['riders'])
    return dict(back_form=dict(zip(cars, _back_form(row, history_records), strict=True)))


def replay_with_form(work, *, private, trained, client, now, progress, form, measure, include_back):
    """Replay the fixed cohort with a form projection bound to each original input time."""
    _need(trained.to_dict()['model_sha256'] == shadow.MODEL_SHA, 'BACK_TRAINING_FROZEN_MODEL_BINDING')
    stores, cache = {}, {}
    history = None
    venues = VenueStore.from_records(())
    stage = 'OFFICIAL_BACK' if include_back else 'OFFICIAL_OPPONENT'

    def inputs(day):
        nonlocal history
        store = stores[day] = records.RecordStore(work, day, index_commit=SOURCE_PIN, reuse_owner_key=True)
        _need(store.head == SOURCE_PIN and store.day == day, 'BACK_TRAINING_ARCHIVE_PIN')
        registry = settlement._load_registry(store, private)
        ids = registry['registered_race_ids']
        _prefetch_targets(store, ids)
        history = (OfficialHistory(store, private, include_back=include_back) if history is None else history.for_day(store))
        cases, holds = {}, Counter()
        for rid in ids:
            meta = store.index['originals'].get(rid)
            if meta is None:
                holds['SAVED_ORIGINAL_MISSING'] += 1
                continue
            try:
                cutoff = clock(meta['cutoff_at'])
                input_at = cutoff - timedelta(minutes=15)
                _need(day != DEVELOPMENT_DAY or input_at >= clock(TRAIN_LABEL_CUTOFF),
                      'BACK_DEVELOPMENT_CLOCK_BEFORE_TRAIN_LABEL_CUTOFF')
                payload = store.read(meta, private)
                original, _ = records.admit_original(store, payload, private, origin_client=client,
                                                      packet_cache=cache)
                _need(clock(original['snapshot']['published_cutoff_at']) == cutoff, 'OFFICIAL_CUTOFF_CHANGED')
                proof = original['origin_receipts']['baseline_origin']
                _need(clock(proof['latest_server_evidence_at']) <= input_at, 'OFFICIAL_ORIGIN_AFTER_T15')
                prior = history.arguments(payload, original, input_at.isoformat())
                row, replay_at, _ = shadow._candidate(store=store, payload=payload, original=original,
                    trained=trained, venues=venues, private=private, client=client, cache=cache,
                    clock=lambda: input_at, official_history=SimpleNamespace(arguments=lambda *_: prior))
                _need(row['race_id'] == rid and clock(replay_at) == input_at and not row['result_rows'] and
                      row['feature_status'] == 'READY', 'BACK_TRAINING_SOURCE_CHANGED')
                projected = form(row, prior['history_records'])
                cases[rid] = dict(day=day, race_id=rid, joint=_joint(trained, row), **projected)
            except HoldoutError as error:
                holds[str(error)] += 1
            except (ValueError, KeyError, TypeError, OSError) as error:
                holds[shadow._source_failure('BACK_TRAINING_SOURCE_UNVERIFIED', error)] += 1
        if progress is not None:
            progress(stage + '_INPUTS_READY', day, len(cases))
        return cases, holds, len(ids)

    def results(day, ids):
        store = stores[day]
        truths, holds = {}, Counter()
        result_at = now()
        if day == TRAIN_DAY:
            ids, late = _training_result_ids(store, ids)
            if late:
                holds['AFTER_TRAINING_LABEL_CUTOFF'] = late
            result_at = clock(TRAIN_LABEL_CUTOFF)
        _prefetch_targets(store, ids, results=True)
        for rid in ids:
            result = settlement._result_row(store, rid, private, store.index['originals'].get(rid), result_at)
            _need(result['day'] == day and result['race_id'] == rid, 'BACK_TRAINING_RESULT_BINDING')
            if result['result_status'] != 'VERIFIED_NORMAL':
                holds[result['result_status']] += 1
                continue
            truths[rid] = tuple(result['top3'])
        if progress is not None:
            progress(stage + '_RESULTS_READY', day, len(truths))
        return truths, holds

    result = measure(inputs, results, frozen_model_sha=shadow.MODEL_SHA, source_pin=SOURCE_PIN)
    return dict(result, frozen_model_created_at=trained.fit_meta['created_at'],
                frozen_model_information_end_day=trained.fit_meta['parameter_information_end_day'])
