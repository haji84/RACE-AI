"""Pre-result registration for a fixed, independently timed lap study."""

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .freeze import _utc


DAY = '2026-12-03'
STUDY_REF = '47072646079:1'
_REGISTRATION_ARCHIVE = '32d8954837758dfac0b3961ed62cca0634cd8ae4'
_ATTESTATION_SHA = 'fce3af2fe89e1247ca68c29cf7ed7cd068e310fb9f15dac5736b67465b85fff3'
# Slot, independent P1 origin, official cutoff, exact official original metadata digest.
_CASES = {
    '202612033811': (
        '1de4c54b6c55741273ba6832aa6d1e524f02f106d7576befa489fcca7ed4b060',
        'ada4643acd5ca7dcb4b35dcacb63baa834a74a65cdd1a8c6568efd4e92bc8359',
        '2026-12-03T11:12:00+00:00',
        '893d26144403e5e1f9c02c5cd084f4a080bb84230933184c2d3284e38e9d1fac',
    ),
    '202612034812': (
        'a4ca0ecdccea03d98b5df42d1c1ba87a6cc2a1d8c371a22c2a566e0517602324',
        'cedfeed8091fd8b66d28bc62e6df9a8a245696960836c2b26ce36d5be1793b31',
        '2026-12-03T11:27:00+00:00',
        '87397c75ae045f77b2b993bed94004d80d9e9c1dab23428087a04c0d58b6e0d2',
    ),
}


def registered_day(day):
    return day == DAY


def check_registered_study(day, study_ref, attestation, cases):
    """Bind the validated retained study and every P1 to the fixed registry."""
    try:
        run_id, attempt = STUDY_REF.split(':')
        expected = [dict(slot_sha256=slot, origin_evidence_sha256=origin, cutoff_at=cutoff)
                    for slot, origin, cutoff, _ in _CASES.values()]
        expected.sort(key=lambda row: row['slot_sha256'])
        run, selection = attestation['run'], attestation['selection']
        if (not registered_day(day) or study_ref != STUDY_REF or selection['day_jst'] != DAY
                or selection['slots'] != [row['slot_sha256'] for row in expected]
                or run['run_id'] != run_id or type(run['attempt']) is not int or run['attempt'] != int(attempt)
                or attestation['early_half_lap_cases'] != len(_CASES) or attestation['cases'] != expected
                or digest({key: value for key, value in attestation.items() if key != 'evidence_sha256'})
                   != attestation['evidence_sha256'] or attestation['evidence_sha256'] != _ATTESTATION_SHA
                or len(cases) != len(_CASES)
                or {case['payload']['race_id'] for case in cases} != _CASES.keys()):
            raise ValueError
        for case in cases:
            payload = case['payload']
            slot, origin, cutoff, source = _CASES[payload['race_id']]
            if (payload['day_jst'] != DAY or payload['slot_sha256'] != slot or payload['cutoff_at'] != cutoff
                    or payload['source_record_sha256'] != source or case['origin']['evidence_sha256'] != origin
                    or not case['early']):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError('GORICAL_LAP_SEGMENT_STUDY_NOT_REGISTERED') from None


def lap_result_set_sha256(store_index, day, at):
    """Identify only complete selected revision chains strictly available by at."""
    if not registered_day(day) or store_index.get('day_jst') != day:
        return None
    at = _utc(at)
    revisions = {}
    try:
        for race, (_, _, cutoff, source) in _CASES.items():
            if digest(store_index['originals'][race]) != source:
                return None
            rows = store_index['results'][race]
            if type(rows) is not list or not 1 <= len(rows) <= 16:
                return None
            last = clock(cutoff)
            seen = set()
            for row in rows:
                observed, result = clock(row['observed_at']), checked_sha(row['evidence_sha256'])
                checked_sha(row['cipher_sha256'])
                if (not last < observed < at or row['kind'] != 'result' or row['race_id'] != race
                        or result in seen or not archive.RUN.fullmatch(row['producer_run_id'])
                        or not archive.COMMIT.fullmatch(row['producer_commit'])
                        or type(row['monetary_complete']) is not bool):
                    return None
                last = observed
                seen.add(result)
            revisions[race] = rows
    except (KeyError, TypeError, ValueError):
        return None
    return digest(dict(registration_archive=_REGISTRATION_ARCHIVE, study_evidence_sha256=_ATTESTATION_SHA,
                       results=revisions))


def plan_lap_segment_audit(repo, day, index_commit, *, at, private_pem, approved_video_only=False):
    """Use the protected records to decide whether to wake the scorer."""
    if not registered_day(day) or not private_pem:
        return None
    at = _utc(at)
    store = records.RecordStore(repo, day, index_commit=index_commit)
    if store.head != index_commit or archive._cmd(
        store.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
        _REGISTRATION_ARCHIVE, store.head, okay=True,
    )[0] != 0:
        raise ValueError('GORICAL_LAP_SEGMENT_RESULT_INDEX_NOT_DESCENDED')
    result_set = lap_result_set_sha256(store.index, day, at)
    if result_set is None:
        return None
    if approved_video_only:
        from .lap_video_approvals import load_approvals

        current_revisions = {
            (store.index['originals'][race]['evidence_sha256'],
             store.index['results'][race][-1]['evidence_sha256'])
            for race in _CASES
        }
        if not any((row['official_original_sha256'], row['result_revision_sha256']) in current_revisions
                   for row in load_approvals(repo, day, as_of=at)):
            return None
    return dict(day=day, index_commit=index_commit, study_ref=STUDY_REF, as_of=at.isoformat(),
                result_set_sha256=result_set)
