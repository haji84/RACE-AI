"""Admit the fixed retrospective venue-affinity split without reading target outcomes."""

from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.official_history import EXTENDED_RESEARCH_LOOKBACK_DAYS, OfficialHistory
from research.chatgpt_dt_r1.policy import clock, digest

from .grade_round_form import _registered_sample
from .official import T15


ARCHIVE_PIN = 'feeab95d4117fff743c6ecce6dbd569dcec6e6b4'
PRELIMINARY_ARCHIVE = 'f46162b5c22cfd063288aedf1d0c441bcddafce1'
PRELIMINARY_STUDY_SHA256 = '28588943d9af23d7d388196f2225ba91d896dd62e9044c550c233314be507c8d'
PRELIMINARY_DAYS = ('2026-12-04', '2026-12-05')
PRELIMINARY_COUNT = 24
TRAIN_DAYS = tuple((date(2026, 11, 23) + timedelta(days=offset)).isoformat() for offset in range(9))
EVAL_DAYS = ('2026-12-02', '2026-12-03', *PRELIMINARY_DAYS)
FIT_FREEZE = clock('2026-12-02T00:00:00+09:00')
TRAINING_MANIFEST_SHA256 = '95f92e000b8cc8a31f3deb67eb03c03b93222a7826b1e095f0705f5e95563921'
EVALUATION_MANIFEST_SHA256 = 'e3b9927e70e0be1ac86ba2acf2851ae66718fadee0a5c9a2cd9726e8e612498f'
SCOPE = 'RETROSPECTIVE_FROZEN_HISTORY_DISJOINT_V1'


def _indexed_by_t15(original):
    return clock(original['observed_at']) <= clock(original['cutoff_at']) - T15


def _training_index(index):
    originals, results = {}, {}
    for race_id, versions in sorted(index['results'].items()):
        original = index['originals'][race_id]
        if not _indexed_by_t15(original):
            continue
        frozen = [version for version in versions if clock(version['observed_at']) < FIT_FREEZE]
        if frozen:
            originals[race_id], results[race_id] = original, frozen
    return dict(originals=originals, results=results)


def _evaluation_frame(index, excluded):
    return [[race_id, original['evidence_sha256']] for race_id, original in sorted(index['originals'].items())
            if race_id not in excluded and _indexed_by_t15(original)]


def _preliminary_exclusions(repo, day, private_pem):
    if day not in PRELIMINARY_DAYS:
        return frozenset()
    # Existing admission verifies the frozen old index and exact selected-original SHA.
    _, _, selected, registration, _ = _registered_sample(repo, PRELIMINARY_ARCHIVE, day, private_pem)
    excluded = frozenset(selected)
    if registration != PRELIMINARY_STUDY_SHA256 or len(excluded) != PRELIMINARY_COUNT:
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_PRELIMINARY_SCOPE')
    return excluded


class _FrozenAffinityHistory(OfficialHistory):
    def __init__(self, store, private_pem, training, selected):
        super().__init__(store, private_pem, include_back=True, preselect_by_verified_roster=True)
        self._training = training
        self._targets = {race_id: clock(store.index['originals'][race_id]['cutoff_at']) for race_id in selected}

    def _store(self, day):
        if day in self._training:
            return self._training[day]
        # The inherited history reader only iterates results in this view. No
        # outside-day RecordStore is opened, including any evaluation day.
        return SimpleNamespace(index={'results': {}})

    def _arguments_for_target(self, target, prediction_at, *, lookback_days=EXTENDED_RESEARCH_LOOKBACK_DAYS):
        cutoff = self._targets.get(target['race_id'])
        if (cutoff is None or cutoff != clock(target['cutoff_at']) or clock(prediction_at) != cutoff - T15
                or clock(prediction_at) < FIT_FREEZE or lookback_days != EXTENDED_RESEARCH_LOOKBACK_DAYS):
            raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_TARGET_CLOCK')
        return super()._arguments_for_target(target, prediction_at, lookback_days=lookback_days)

    def _latest(self, store, original, versions, at):
        race_id = original['race_id']
        if (self._training.get(store.day) is not store or store.index['originals'].get(race_id) != original
                or store.index['results'].get(race_id) != versions):
            raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_TRAINING_SCOPE')
        row = super()._latest(store, original, versions, min(at, FIT_FREEZE))
        if row is not None and (row['race_class'] == 'L1'
                                or clock(row['source_verified_at']) > clock(original['cutoff_at']) - T15):
            return None
        return row

    def for_day(self, store):
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_RESELECT_SAMPLE_REQUIRED')

    def with_half_lap(self, store):
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_UNREGISTERED_HISTORY_PROJECTION')


@dataclass(frozen=True)
class RetainedVenueAffinitySample:
    store: records.RecordStore = field(repr=False)
    selected: tuple[str, ...] = field(repr=False)
    history: OfficialHistory = field(repr=False)
    evidence: dict


def load_retained_venue_affinity_sample(repo, index_commit, day, private_pem):
    """Bind training index revisions and original-only targets at a protected archive pin."""
    if index_commit != ARCHIVE_PIN or day not in EVAL_DAYS or not isinstance(private_pem, bytes) or not private_pem:
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_FIXED_SCOPE')
    repo = Path(repo)
    training, train_manifest = {}, {}
    for train_day in TRAIN_DAYS:
        original_store = records.RecordStore(repo, train_day, index_commit=index_commit, reuse_owner_key=True)
        scoped = copy(original_store)
        scoped.index = deepcopy(_training_index(original_store.index))
        training[train_day] = scoped
        train_manifest[train_day] = [[race_id, scoped.index['originals'][race_id]['evidence_sha256'],
                                     [revision['evidence_sha256'] for revision in revisions]]
                                    for race_id, revisions in scoped.index['results'].items()]
    if digest(train_manifest) != TRAINING_MANIFEST_SHA256:
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_TRAINING_MANIFEST_CHANGED')

    store, evaluation = None, {}
    for eval_day in EVAL_DAYS:
        target = records.RecordStore(repo, eval_day, index_commit=index_commit, reuse_owner_key=True)
        excluded = _preliminary_exclusions(repo, eval_day, private_pem)
        evaluation[eval_day] = _evaluation_frame(target.index, excluded)
        if eval_day == day:
            store = target
    if digest(evaluation) != EVALUATION_MANIFEST_SHA256:
        raise ValueError('GORICAL_RETAINED_VENUE_AFFINITY_EVALUATION_MANIFEST_CHANGED')
    selected = tuple(race_id for race_id, _ in evaluation[day])
    evidence = dict(scope=SCOPE, archive_commit=index_commit, day=day,
                    fit_first_day=TRAIN_DAYS[0], fit_last_day=TRAIN_DAYS[-1],
                    fit_result_revisions_strictly_before='2026-12-02T00:00:00+09:00',
                    training_manifest_sha256=TRAINING_MANIFEST_SHA256,
                    evaluation_manifest_sha256=EVALUATION_MANIFEST_SHA256,
                    preliminary_study_sha256=PRELIMINARY_STUDY_SHA256,
                    training_index_candidates=sum(map(len, train_manifest.values())),
                    evaluation_original_candidates={key: len(value) for key, value in evaluation.items()},
                    selected_originals_sha256=digest(evaluation[day]), independent_future_races=0)
    return RetainedVenueAffinitySample(store, selected, _FrozenAffinityHistory(store, private_pem, training, selected),
                                      evidence)
