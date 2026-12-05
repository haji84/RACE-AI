"""Score one retained prospective last-half-lap interval pilot."""

from math import fsum

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient
from research.chatgpt_dt_r1.official_history import OfficialHistory
from research.chatgpt_dt_r1.policy import checked_day, checked_sha, clock, digest
from research.chatgpt_dt_r1.venues import VenueStore

from . import final_lap_prospective as study
from .freeze import _git_pin, _utc
from .joint_finish_time import _ARMS, _bound_official_timing, _interval_case_metrics, _official_interval, _registrations
from .official import T15, _source_bundle, official_history_record


SCHEMA = 'GORICAL_PROSPECTIVE_JOINT_FINISH_INTERVAL_SCORE_PUBLIC_V1'
SCOPE = 'PRIVATE_PROSPECTIVE_JOINT_FINISH_INTERVAL_RESEARCH'
_ENDPOINT = 'OFFICIAL_EXACTA_AND_LAST_HALF_LAP_DIFFERENCE_INSIDE_DISPLAY_INTERVAL_V1'
_INVALID = 'GORICAL_PROSPECTIVE_JOINT_FINISH_INTERVAL_PROVENANCE'
_ERRORS = (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError)


class _Hold(ValueError):
    """Fixed diagnostic label for the owner-encrypted metrics."""


def _ancestor(repo, earlier, later):
    return archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
                        earlier, later, okay=True)[0] == 0


def _store(repo, day, pin):
    store = records.RecordStore(repo, day, index_commit=pin, reuse_owner_key=True)
    if store.head != pin:
        raise ValueError(_INVALID)
    return store


def _reader(store, private_pem):
    return OfficialHistory(store, private_pem, include_back=True, preselect_by_verified_roster=True)


def _frozen_samples(repo, day, origin_pin, readback, case, private_pem, stores, client, cache, venues):
    original = case['payload']
    cutoff, input_at = clock(original['cutoff_at']), clock(original['input_at'])
    if original['day_jst'] != day or not input_at <= readback < cutoff - T15:
        raise _Hold('frozen_input_clock_mismatch')
    source_pin = _git_pin(original['archive_commit'])
    if not _ancestor(repo, source_pin, origin_pin):
        raise _Hold('frozen_source_archive_lineage')
    if source_pin not in stores:
        store = _store(repo, day, source_pin)
        stores[source_pin] = store, _reader(store, private_pem)
    store, reader = stores[source_pin]
    source = _source_bundle(store, original['race_id'], private_pem=private_pem, client=client,
                            cache=cache, reader=reader, venues=venues, at=original['input_at'])
    meta = source.comparison_args['original_meta']
    if (meta != store.index['originals'].get(original['race_id'])
            or digest(meta) != original['source_record_sha256']):
        raise _Hold('frozen_official_original_mismatch')
    samples = study.reproduce_joint_finish_samples(original, source)
    if study.joint_finish_samples_sha256(samples) != checked_sha(case['joint_finish_samples_sha256']):
        raise _Hold('joint_finish_samples_mismatch')
    return meta, _registrations(source.card['entrants']), samples


def _score_case(selected, current, reader, original, frozen, private_pem, at):
    race, cutoff = original['race_id'], clock(original['cutoff_at'])
    meta, roster, samples = frozen
    if at <= cutoff:
        raise _Hold('official_result_clock_pending')
    if any(store.index['originals'].get(race) != meta for store in (selected, current)):
        raise _Hold('official_original_mismatch')
    versions = selected.index['results'].get(race, [])
    if versions != current.index['results'].get(race, []):
        raise _Hold('official_result_revision_superseded')
    if not versions:
        raise _Hold('official_result_missing')
    if any(clock(row['observed_at']) >= at for row in versions):
        raise _Hold('official_result_clock_pending')
    result = reader._latest(selected, meta, versions, at)
    truth = official_history_record(result, at.isoformat()) if result else None
    if truth is None:
        raise _Hold('strict_official_result_held')
    revision = checked_sha(result['result_revision_evidence_sha256'])
    if (versions[-1]['evidence_sha256'] != revision
            or clock(versions[-1]['observed_at']) != clock(result['result_at'])):
        raise _Hold('official_result_revision_mismatch')
    if (truth['race_id'] != race or truth['activity_day'] != original['day_jst']
            or clock(result['cutoff_at']) != cutoff
            or result['source_original_evidence_sha256'] != meta['evidence_sha256']
            or _registrations(truth['entrants']) != roster
            or set(truth['finish']) != set(samples[0])):
        raise _Hold('official_result_field_mismatch')
    try:
        times = _bound_official_timing(selected, meta, versions, result, private_pem)
        top2 = truth['finish'][:2]
        interval = _official_interval(top2, times)
    except _ERRORS:
        raise _Hold('exact_timing_revision_held') from None
    if interval is None:
        raise _Hold('missing_top2_timing')
    return dict(result_revision_sha256=revision, **_interval_case_metrics(samples, top2, interval))


def score_prospective_joint_finish(repo, day, index_commit, run_id, attempt, private_pem, *, at, archive_tip):
    """Return a public receipt and exact metrics for the existing owner seal."""
    try:
        checked_day(day)
        at, pin, tip = _utc(at), _git_pin(index_commit), _git_pin(archive_tip)
        if not private_pem or not _ancestor(repo, pin, tip):
            raise ValueError(_INVALID)
        proof, cases = study.read_verified_lap_study(repo, day, pin, run_id, attempt, private_pem)
        count = proof['joint_finish_interval_cases']
        if type(count) is not int or not 1 <= count == len(cases) <= study.MAX_JOINT_FINISH_CASES:
            raise ValueError(_INVALID)
        attestation = checked_sha(proof['evidence_sha256'])
        source_study = dict(selection=proof['selection'], run=proof['run'])
        origin_pin = _git_pin(source_study['selection']['origin_sha'])
        readback = clock(proof['readback_completed_at'])
        client, cache, venues, stores = GitHubEvidenceClient(), {}, VenueStore.load(), {}
        selected = _store(repo, day, pin)
        current = selected if tip == pin else _store(repo, day, tip)
        reader = _reader(selected, private_pem)
    except _ERRORS:
        raise ValueError(_INVALID) from None

    details, replayed, scores = [], [], []
    # Reproduce the entire admitted set before reading any official outcome.
    for case in cases:
        original = case['payload']
        detail = dict(race_id=original['race_id'], slot_sha256=original['slot_sha256'])
        details.append(detail)
        try:
            frozen = _frozen_samples(repo, day, origin_pin, readback, case, private_pem,
                                     stores, client, cache, venues)
        except _Hold as hold:
            detail['hold'] = str(hold)
        except _ERRORS:
            detail['hold'] = 'frozen_input_or_samples_held'
        else:
            replayed.append((original, detail, frozen))

    for original, detail, frozen in replayed:
        try:
            scored = _score_case(selected, current, reader, original, frozen, private_pem, at)
        except _Hold as hold:
            detail['hold'] = str(hold)
        except _ERRORS:
            detail['hold'] = 'official_result_archive_or_admission_held'
        else:
            detail.update(scored)
            scores.append(scored)

    paired = len(scores)
    report = dict(schema=SCHEMA, scope=SCOPE, day_jst=day, official_index_commit=pin, observed_archive_commit=tip,
                  attestation_sha256=attestation, selected_races=count, paired_races=paired, held_races=count - paired,
                  operational_model_changed=False,
                  state='SCORED_RESEARCH_ONLY' if paired else 'HELD_NO_OFFICIAL_INTERVALS')
    report['evidence_sha256'] = digest(report)
    summary = {
        arm: dict(mean_raw_mass=fsum(row[arm]['raw_mass'] for row in scores) / paired,
                  mean_log_loss=fsum(row[arm]['log_loss'] for row in scores) / paired)
        for arm in _ARMS
    } if paired else {}
    loss_difference = (summary[_ARMS[0]]['mean_log_loss'] - summary[_ARMS[1]]['mean_log_loss']) if paired else None
    return report, dict(report=report, source_study=source_study, endpoint=_ENDPOINT, scores=summary, cases=details,
                        same_trial_minus_factorized_mean_log_loss=loss_difference)
