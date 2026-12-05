"""Admit the registered joint finish pilot after all four official results arrive."""

from race_ai import keirin_nationwide_cipher_history as archive
from race_ai import keirin_official_nationwide_records as records
from research.chatgpt_dt_r1.policy import clock, digest

from .final_lap_prospective import checked_run
from .freeze import _slot, _utc


DAY = '2026-12-06'
RETAINED_ARCHIVE = 'e33ac7855fd98fc87a399fe059fa80f376c7ebd7'
ORIGIN_ARCHIVE = 'c9f868e84987e5a78a6e65d9abc311929a0363a1'
ATTESTATION = '7f637b7ebbd78007a8d04f0495ca2918e6a59cf95d03db32a08c304d1384993a'
SOURCE_RUN = '47566796960'
SOURCE_CODE = 'b11a5d8edadb07e7ba6ba0d876322d836d58a5ec'
JOB = 'joint-finish-interval-score'
WORKFLOW = '.github/workflows/keirin-gorical-score.yml'
EVENTS = ('repository_dispatch', 'workflow_run', 'schedule')

# Race, official cutoff and original metadata digest fixed by the pre-race study.
_CASES = {
    '202612067401': ('2026-12-05T23:47:00+00:00', '5f735d427b3e83c61eabcb108724dbc5d75f3890649927448468c3d2e5c903c8'),
    '202612067403': ('2026-12-06T00:27:00+00:00', '68b2f37ddf67da4cb00ffb034e765dd0e0a9a57d40c70983f82e8c9900524be8'),
    '202612062303': ('2026-12-06T00:37:00+00:00', 'c433b0991b22bd2e19a509ff145e85c5ab3c9df317278b60739fa44e50bc4720'),
    '202612067404': ('2026-12-06T00:47:00+00:00', 'c0cac0cc353887c0e29f10dbefb44c278909da08933d7cdc58f23d339ad79580'),
}


def registered_source():
    selection = dict(day_jst=DAY, origin_sha=ORIGIN_ARCHIVE, slots=sorted(_slot(DAY, race) for race in _CASES))
    return selection, checked_run(SOURCE_RUN, 1, SOURCE_CODE)


def archive_ancestor(repo, base, tip):
    return archive._cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', base, tip, okay=True)[0] == 0


def _registered_revisions(index, at):
    if index['day_jst'] != DAY:
        return None
    selected = {}
    for race, (cutoff, source) in _CASES.items():
        original, rows = index['originals'].get(race), index['results'].get(race)
        if original is None or digest(original) != source or not rows:
            return None
        observed = [clock(row['observed_at']) for row in rows]
        if (not clock(cutoff) < observed[0] <= observed[-1] < at
                or not all(a < b for a, b in zip(observed, observed[1:]))
                or len({row['evidence_sha256'] for row in rows}) != len(rows)):
            return None
        selected[race] = rows
    return selected


def plan_joint_finish_score(repo, index_commit, *, at, notice=None, completion=None):
    """Select only complete official revision chains following the archived witness."""
    at = _utc(at)
    if at <= max(clock(cutoff) for cutoff, _ in _CASES.values()) or (notice is not None and notice['day'] != DAY):
        return None
    store = records.RecordStore(repo, DAY, index_commit=index_commit)
    if store.head != index_commit or not archive_ancestor(store.repo, RETAINED_ARCHIVE, store.head):
        raise ValueError('GORICAL_JOINT_FINISH_ARCHIVE_LINEAGE')
    revisions = _registered_revisions(store.index, at)
    if revisions is None:
        return None
    producer = notice if notice is not None else completion
    if producer is not None and not any(
            rows[-1]['producer_run_id'] == str(producer['run_id'])
            and rows[-1]['producer_commit'] == producer['head_sha']
            and (notice is None or rows[-1]['evidence_sha256'] == notice['result_sha256'])
            for rows in revisions.values()):
        return None
    result_set = digest(dict(study_attestation=ATTESTATION, official_results=revisions))
    return dict(index_commit=index_commit, as_of=at.isoformat(), result_set_sha256=result_set)


def checked_request(repo, request, *, archive_tip, now):
    """Recheck the official request at its own clock and screen later replacements."""
    if type(request) is not dict or request.keys() != {'index_commit', 'as_of', 'result_set_sha256'}:
        raise ValueError('GORICAL_JOINT_FINISH_REQUEST')
    at = clock(request['as_of'])
    if at > _utc(now) or plan_joint_finish_score(repo, request['index_commit'], at=at) != request:
        raise ValueError('GORICAL_JOINT_FINISH_REQUEST')
    if archive_tip != request['index_commit']:
        latest = (plan_joint_finish_score(repo, archive_tip, at=now)
                  if archive_ancestor(repo, request['index_commit'], archive_tip) else None)
        if latest is None or latest['result_set_sha256'] != request['result_set_sha256']:
            raise ValueError('GORICAL_JOINT_FINISH_RESULT_SET_SUPERSEDED')
    return at


def trusted_score_run(repo, env):
    expected = {
        'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'haji84/RACE-AI', 'GITHUB_REPOSITORY_ID': '1416489937',
        'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': JOB,
        'GITHUB_WORKFLOW_REF': f'haji84/RACE-AI/{WORKFLOW}@refs/heads/main',
    }
    if any(env.get(key) != value for key, value in expected.items()) or env.get('GITHUB_EVENT_NAME') not in EVENTS:
        raise ValueError('GORICAL_JOINT_FINISH_UNTRUSTED_RUNTIME')
    run = checked_run(env.get('GITHUB_RUN_ID', ''), int(env.get('GITHUB_RUN_ATTEMPT', '0')), env.get('GITHUB_SHA', ''))
    if archive._cmd(repo, '--no-replace-objects', 'rev-parse', '--verify', 'HEAD')[1] != run['code_sha']:
        raise ValueError('GORICAL_JOINT_FINISH_CHECKOUT_CHANGED')
    return run
