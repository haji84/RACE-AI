"""Pre-result registrations for independently timed lap studies."""

from dataclasses import dataclass

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import checked_sha, clock, digest

from .freeze import _utc


@dataclass(frozen=True)
class _Registration:
    study_ref: str
    archive_commit: str
    attestation_sha256: str
    # Slot, independent P1 origin, official cutoff, exact official original metadata digest.
    cases: dict[str, tuple[str, str, str, str]]


_REGISTRATIONS = {
    '2026-12-03': _Registration(
        study_ref='47072646079:1',
        archive_commit='32d8954837758dfac0b3961ed62cca0634cd8ae4',
        attestation_sha256='fce3af2fe89e1247ca68c29cf7ed7cd068e310fb9f15dac5736b67465b85fff3',
        cases={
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
        },
    ),
    '2026-12-05': _Registration(
        study_ref='47406790728:1',
        archive_commit='24fbf2af7c23514157b7ce29ac2431e3ff6ddcec',
        attestation_sha256='486667a3ca867d5ba4c413dd8b82bedb0c6c0affc5e5cfc40467183b9c08f1bb',
        cases={
            '202612057402': (
                '7ce2f05b9048eabc94fcc9b5b2f577a310d463ee992f8d2c686eec5483657eb0',
                '4d0d244e2f17a6ab17c09d643b1161ac916cee077ab57129c40c3c67f7046fab',
                '2026-12-05T00:07:00+00:00',
                'b8bffe73aee32df8fee27a3ec1dd3ddfb8a8bc93ff5dd7d1b0bee29b82dfa237',
            ),
            '202612052302': (
                '99d20d3d6e6ece8c50f1958a019108f56677f1def7a37d285bf49e2c5311c406',
                '5cc6e55af7e3dad2898624421f4bd125befc483edad1a92dc2bdb53351cbc67e',
                '2026-12-05T00:17:00+00:00',
                'f1d2177259650fd411d6e8e60e7be3c64441dd82c6def9d6c464deb91cdf7370',
            ),
        },
    ),
}


def registered_day(day):
    return day in _REGISTRATIONS


def check_registered_study(day, study_ref, attestation, cases):
    """Bind the validated retained study and every P1 to the fixed registry."""
    try:
        registration = _REGISTRATIONS[day]
        run_id, attempt = registration.study_ref.split(':')
        registered = registration.cases
        expected = [dict(slot_sha256=slot, origin_evidence_sha256=origin, cutoff_at=cutoff)
                    for slot, origin, cutoff, _ in registered.values()]
        expected.sort(key=lambda row: row['slot_sha256'])
        run, selection = attestation['run'], attestation['selection']
        if (study_ref != registration.study_ref or selection['day_jst'] != day
                or selection['slots'] != [row['slot_sha256'] for row in expected]
                or run['run_id'] != run_id or type(run['attempt']) is not int or run['attempt'] != int(attempt)
                or attestation['early_half_lap_cases'] != len(registered) or attestation['cases'] != expected
                or digest({key: value for key, value in attestation.items() if key != 'evidence_sha256'})
                   != attestation['evidence_sha256']
                or attestation['evidence_sha256'] != registration.attestation_sha256
                or len(cases) != len(registered)
                or {case['payload']['race_id'] for case in cases} != registered.keys()):
            raise ValueError
        for case in cases:
            payload = case['payload']
            slot, origin, cutoff, source = registered[payload['race_id']]
            if (payload['day_jst'] != day or payload['slot_sha256'] != slot or payload['cutoff_at'] != cutoff
                    or payload['source_record_sha256'] != source or case['origin']['evidence_sha256'] != origin
                    or not case['early']):
                raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError('GORICAL_LAP_SEGMENT_STUDY_NOT_REGISTERED') from None


def lap_result_set_sha256(store_index, day, at):
    """Identify only complete selected revision chains strictly available by at."""
    registration = _REGISTRATIONS.get(day)
    if registration is None or store_index.get('day_jst') != day:
        return None
    at = _utc(at)
    revisions = {}
    try:
        for race, (_, _, cutoff, source) in registration.cases.items():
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
    return digest(dict(registration_archive=registration.archive_commit,
                       study_evidence_sha256=registration.attestation_sha256, results=revisions))


def plan_lap_segment_audit(repo, day, index_commit, *, at, private_pem, approved_video_only=False):
    """Use the protected records to decide whether to wake the scorer."""
    registration = _REGISTRATIONS.get(day)
    if registration is None or not private_pem:
        return None
    at = _utc(at)
    store = records.RecordStore(repo, day, index_commit=index_commit)
    if store.head != index_commit or archive._cmd(
        store.repo, '--no-replace-objects', 'merge-base', '--is-ancestor',
        registration.archive_commit, store.head, okay=True,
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
            for race in registration.cases
        }
        if not any((row['official_original_sha256'], row['result_revision_sha256']) in current_revisions
                   for row in load_approvals(repo, day, as_of=at)):
            return None
    return dict(day=day, index_commit=index_commit, study_ref=registration.study_ref, as_of=at.isoformat(),
                result_set_sha256=result_set)
