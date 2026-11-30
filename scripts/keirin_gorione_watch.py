"""Read-only decision for the existing official SP watchdog's GORIONE follow-up."""

from __future__ import annotations

import argparse
from base64 import b64decode
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha1, sha256
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote
import zipfile

try:
    from scripts import keirin_official_sp_watchdog as sp
except ModuleNotFoundError:
    # The installed watchdog can invoke this file with Python's isolated mode.
    sibling = Path(__file__).with_name('keirin_official_sp_watchdog.py').resolve()
    running = sys.modules['__main__']
    if Path(getattr(running, '__file__', '')).resolve() == sibling:
        sp = running
    else:
        spec = importlib.util.spec_from_file_location('existing_official_sp_watchdog', sibling)
        sp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sp)


BASE = 'dt-r1-official-blind-day'
FREEZE, READ, PUBLISH, SCORE = ('gorione-freeze', 'gorione-readback', 'gorione-publish', 'gorione-score')
MODES = (BASE, FREEZE, READ, PUBLISH, SCORE)
SCHEMA = 'RACE_AI_KEIRIN_GORIONE_WATCH_V1'
WORKFLOW = 'keirin-result-live.yml'
WORKFLOW_PATH = '.github/workflows/' + WORKFLOW
WORKFLOW_API = f'{sp.REPO_API}/actions/workflows/{WORKFLOW}'
INDEX_ROOT = 'state/keirin/ab/official-sp/v1'
INDEX_SCHEMA = 'RACE_AI_KEIRIN_OFFICIAL_SP_EVIDENCE_INDEX_V1'
SEALED_SCHEMA = 'RACE_AI_KEIRIN_OFFICIAL_EVIDENCE_ENCRYPTED_V1'
OWNER_KEY_SHA = '1963d13558d115ce261f224b97d385bd09c65a70c91fb23237f91aa9840bb3a1'
REPORT_SCHEMA = 'RACE_AI_KEIRIN_GORIONE_PROSPECTIVE_V1'
PUBLIC_SCHEMA = 'RACE_AI_KEIRIN_PUBLIC_GORIONE_V1'
BASE_SHA = '5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c'
MODEL_SHA = '3b44ca6740b3f4656a2a6052569927150abe6c1f19311ae4c180a8e42712639d'
CUTOFF_MARGIN = timedelta(minutes=15)
BUFFER = {BASE: 60, FREEZE: 42, READ: 25, PUBLISH: 2}
LIMIT = 100
RUN_PAGES = 3
CIPHER_LIMIT = 24 * 1024 * 1024
HOLD = 'HOLD_GORIONE_UNVERIFIED_EVIDENCE'


def _sha(value):
    return type(value) is str and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def _time(value):
    sp.require(type(value) is str, HOLD)
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    sp.require(result.tzinfo is not None, HOLD)
    return result


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _branch(gh, name):
    branch = sp.metadata(gh, f'{sp.REPO_API}/branches/{quote(name, safe="")}')
    head = branch.get('commit', {}).get('sha')
    sp.require(branch.get('name') == name and sp.sha(head), HOLD)
    return head


def _blob(gh, path, head, limit):
    endpoint = f'{sp.REPO_API}/contents/{path}?ref={head}'
    entry = sp.metadata(gh, endpoint)
    size, pin = entry.get('size'), entry.get('sha')
    sp.require(entry.get('path') == path and entry.get('type') == 'file' and sp.sha(pin) and
               type(size) is int and 0 < size <= limit, HOLD)
    if entry.get('encoding') == 'base64':
        raw = b64decode(''.join(entry['content'].splitlines()), validate=True)
    else:
        sp.require(entry.get('encoding') == 'none' and entry.get('content') == '', HOLD)
        raw = gh(('api', '--hostname', 'github.com', '-H', 'Accept: application/vnd.github.raw+json', endpoint))
    sp.require(len(raw) == size and sha1(f'blob {size}\0'.encode() + raw).hexdigest() == pin, HOLD)
    return raw


def _index(gh, day, now):
    head = _branch(gh, sp.ARCHIVE_BRANCH)
    root = f'{INDEX_ROOT}/{day}'
    try:
        index = sp.decode(_blob(gh, f'{root}/index.json', head, 2_000_000), 2_000_000, HOLD)
    except sp.Hold:
        raise sp.Hold('WAIT_OFFICIAL_SAME_DAY_INDEX') from None
    registry, originals, results = (index.get(key) for key in ('registry', 'originals', 'results'))
    sp.require(index.get('schema') == INDEX_SCHEMA and index.get('day_jst') == day and
        type(registry) is dict and type(originals) is dict and type(results) is dict and
        results.keys() <= originals.keys() and len(originals) <= 600, 'WAIT_OFFICIAL_SEALED_COVERAGE')
    sp.require(bool(originals), 'WAIT_OFFICIAL_SEALED_COVERAGE')
    for name, item in [('registry', registry), *[('original', x) for x in originals.values()]]:
        sp.require(item['kind'] == name and _sha(item['evidence_sha256']) and _sha(item['cipher_sha256']) and
            sp.sha(item['producer_commit']) and re.fullmatch(r'[1-9][0-9]{0,17}', item['producer_run_id']) and
            _time(item['observed_at']) <= now, HOLD)
    for rid, item in originals.items():
        sp.require(re.fullmatch(day.replace('-', '') + r'[0-9]{2}(?:0[1-9]|1[0-2])', rid) and
            item.get('race_id') == rid and _sha(item.get('baseline_cipher_sha256')) and
            _time(item['cutoff_at']).astimezone(sp.JST).date().isoformat() == day and
            _time(item['observed_at']) <= _time(item['cutoff_at']) - CUTOFF_MARGIN, HOLD)
    for rid, revisions in results.items():
        sp.require(type(revisions) is list and 0 < len(revisions) <= 16, HOLD)
        for item in revisions:
            sp.require(item['kind'] == 'result' and item['race_id'] == rid and _sha(item['cipher_sha256'])
                and _sha(item['evidence_sha256']) and type(item['monetary_complete']) is bool and
                _time(item['observed_at']) <= now, HOLD)
    return head, root, registry, originals, results


def _check_cipher(gh, root, head, day, meta):
    raw = _blob(gh, f"{root}/{meta['evidence_sha256']}.sealed.json", head, CIPHER_LIMIT)
    envelope = sp.decode(raw, CIPHER_LIMIT, HOLD)
    sp.require(sha256(raw).hexdigest() == meta['cipher_sha256'] and envelope.get('schema') == SEALED_SCHEMA and
        envelope.get('owner_RSA_SPKI_sha256') == OWNER_KEY_SHA and
        envelope.get('day_jst') == day and envelope.get('observed_at') == meta['observed_at'] and
        envelope.get('evidence_plaintext_sha256') == meta['evidence_sha256'], HOLD)


def _run_list(gh, day, target, workflow_id, now):
    midnight = datetime.combine(target, time(), sp.JST).astimezone(timezone.utc)
    day_end = midnight + timedelta(days=1)
    upper = day_end + timedelta(hours=2) - timedelta(seconds=1)
    dates = quote('..'.join(at.isoformat().replace('+00:00', 'Z') for at in (midnight, upper)), safe='')
    url = f'{WORKFLOW_API}/runs?branch=main&event=workflow_dispatch&created={dates}&per_page={LIMIT}'
    rows, count = sp.listing(sp.metadata(gh, url), 'workflow_runs', LIMIT, HOLD)
    sp.require(count <= RUN_PAGES * LIMIT, 'HOLD_MARKED_RUN_LIST_OVERFLOW')
    for page in range(2, (count + LIMIT - 1) // LIMIT + 1):
        response = sp.metadata(gh, f'{url}&page={page}')
        sp.require(response.get('total_count') == count, 'WAIT_MARKED_RUN_LIST_CHANGED')
        limit = min(LIMIT, count - (page - 1) * LIMIT)
        batch, _ = sp.listing(response, 'workflow_runs', limit, 'WAIT_MARKED_RUN_LIST_CHANGED')
        rows.extend(batch)
    sp.require(len(rows) == count and all(sp.positive_id(run.get('id')) for run in rows) and
               len({run['id'] for run in rows}) == count, 'WAIT_MARKED_RUN_LIST_CHANGED')
    titles = {f'KEIRIN GORIONE {mode} {day}': mode for mode in MODES}
    marked = {}
    for run in rows:
        mode = titles.get(run.get('display_title'))
        if mode is None:
            continue
        sp.require(mode not in marked, 'HOLD_DUPLICATE_MARKED_RUN')
        sp.require(run.get('head_branch') == 'main' and run.get('path') == WORKFLOW_PATH and
            run.get('event') == 'workflow_dispatch' and run.get('workflow_id') == workflow_id and
            sp.positive_id(run.get('id')) and run.get('run_attempt') == 1 and sp.sha(run.get('head_sha')) and
            all(run.get(field, {}).get('id') == sp.REPO_ID and run[field].get('full_name') == sp.REPO
                for field in ('repository', 'head_repository')), HOLD)
        created = sp.utc(run.get('created_at'), now)
        sp.require(midnight <= created <= upper and (mode == SCORE or created < day_end) and
                   all(other['id'] != run['id'] for other in marked.values()), HOLD)
        marked[mode] = run
    return marked


def next_stage(runs, now, first_cutoff):
    for mode in MODES:
        if mode in runs:
            run = runs[mode]
            if run['status'] in sp.ACTIVE:
                raise sp.Hold('WAIT_MARKED_RUN_ACTIVE')
            sp.require(run['status'] == 'completed' and run['conclusion'] == 'success', 'HOLD_MARKED_RUN_FAILED')
            continue
        sp.require(not (set(MODES[MODES.index(mode) + 1:]) & runs.keys()), 'HOLD_MARKED_RUN_SEQUENCE')
        if mode in BUFFER:
            sp.require(now + timedelta(minutes=BUFFER[mode]) <= first_cutoff, 'HOLD_INSUFFICIENT_CUTOFF_MARGIN')
        return mode
    return 'COMPLETE'


def _receipt(gh, run, now):
    run_id = run['id']
    jobs, count = sp.listing(sp.metadata(gh, f'{sp.REPO_API}/actions/runs/{run_id}/jobs?per_page=100'),
                             'jobs', LIMIT, HOLD)
    sp.require(count <= LIMIT, HOLD)
    active = [j for j in jobs if j.get('name') == 'observe-results']
    sp.require(len(active) == 1, HOLD)
    job = active[0]
    start, end = (sp.utc(job.get(key), now) for key in ('started_at', 'completed_at'))
    sp.require(job.get('run_id') == run_id and job.get('head_sha') == run['head_sha'] and
        job.get('conclusion') == 'success' and job.get('status') == 'completed' and
        sp.positive_id(job.get('id')) and start <= end <= now, HOLD)
    name = f'keirin-result-live-receipt-{run_id}'
    items, count = sp.listing(sp.metadata(gh, f'{sp.REPO_API}/actions/runs/{run_id}/artifacts?name={name}&per_page=1'),
                              'artifacts', 1, HOLD)
    sp.require(count == 1, HOLD)
    a = items[0]
    upload = sp.utc(a.get('created_at'), now)
    lineage = a.get('workflow_run', {})
    size = a.get('size_in_bytes')
    sp.require(a.get('name') == name and a.get('expired') is False and sp.positive_id(a.get('id')) and
        type(size) is int and 0 < size <= sp.ARTIFACT_LIMIT and start <= upload <= end and
        lineage.get('id') == run_id and lineage.get('head_sha') == run['head_sha'] and
        lineage.get('head_branch') == 'main' and lineage.get('repository_id') == lineage.get('head_repository_id') == sp.REPO_ID, HOLD)
    raw = sp.api(gh, f"{sp.REPO_API}/actions/artifacts/{a['id']}/zip")
    sp.require(len(raw) == size and a.get('digest') == 'sha256:' + sha256(raw).hexdigest(), HOLD)
    with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
        members = bundle.infolist()
        sp.require(len(members) == 1 and members[0].filename == 'summary.json' and
            0 < members[0].file_size <= sp.ARTIFACT_LIMIT and not (members[0].flag_bits & 1), HOLD)
        report = sp.decode(bundle.read(members[0]), sp.ARTIFACT_LIMIT, HOLD)
    sp.require(report.get('reader_run_id') == str(run_id) and report.get('reader_code_commit') == run['head_sha'], HOLD)
    return report, end


def decide(gh, *, day, now):
    decision = dict(schema=SCHEMA, day_jst=day, action='HOLD')
    try:
        target = date.fromisoformat(day)
        sp.require(day == target.isoformat() and day >= '2026-12-01' and now.tzinfo is not None,
                   'HOLD_NOT_CURRENT_JST_DAY')
        local = now.astimezone(sp.JST)
        previous_score_grace = target == local.date() - timedelta(days=1) and local.hour < 2
        sp.require(target == local.date() or previous_score_grace, 'HOLD_NOT_CURRENT_JST_DAY')
        index_head, root, registry, originals, results = _index(gh, day, now)
        first_race = min(originals.values(), key=lambda item: _time(item['cutoff_at']))
        first_cutoff = _time(first_race['cutoff_at'])
        head = sp.main_head(gh)
        workflow = sp.metadata(gh, WORKFLOW_API)
        sp.require(workflow.get('path') == WORKFLOW_PATH and workflow.get('state') == 'active' and
            sp.positive_id(workflow.get('id')), HOLD)
        runs = _run_list(gh, day, target, workflow['id'], now)
        mode = next_stage(runs, now, first_cutoff)
        sp.require(not previous_score_grace or mode in (SCORE, 'COMPLETE'), 'HOLD_NOT_CURRENT_JST_DAY')
        ids = {}
        reports = {}
        for candidate in MODES[:MODES.index(mode)] if mode in MODES else MODES:
            logged = runs[candidate]
            ids[candidate] = str(logged['id'])
            report, end = _receipt(gh, logged, now)
            reports[candidate] = report
            sp.require(report.get('day_jst') == day, HOLD)
            if candidate in (BASE, FREEZE, READ):
                sp.require(end <= first_cutoff - CUTOFF_MARGIN, 'HOLD_SERVER_T15')
            if candidate == BASE:
                forecast = report.get('forecast_races')
                registered = report.get('registered_races')
                sp.require(type(forecast) is int and type(registered) is int and
                    0 < forecast <= len(originals) <= registered <= 600 and report.get('model_sha256') == BASE_SHA and
                    report.get('target_result_reads_before_freeze') == 0 and _sha(report.get('forecast_cipher_sha256')) and
                    sp.sha(report.get('source_archive_commit')), HOLD)
                if mode == FREEZE:
                    sp.require(logged['head_sha'] == head, 'HOLD_MAIN_MOVED_NO_DISPATCH')
            else:
                sp.require(report.get('base_producer_run_id') == ids[BASE] and
                    report.get('schema') == REPORT_SCHEMA and report.get('model_sha256') == {'gorione': MODEL_SHA}, HOLD)
                if candidate in (READ, PUBLISH, SCORE):
                    sp.require(str(report.get('producer_run_id')) == ids[FREEZE], HOLD)
                if candidate == FREEZE:
                    sp.require(report.get('state') == 'GORIONE_PROSPECTIVE_CIPHER_SAVED', HOLD)
                    if mode == READ:
                        sp.require(logged['head_sha'] == head, 'HOLD_MAIN_MOVED_NO_DISPATCH')
                if candidate == READ:
                    sp.require(report.get('state') == 'GORIONE_PROSPECTIVE_INDEPENDENT_READBACK' and
                        logged['head_sha'] == runs[FREEZE]['head_sha'] and report.get('target_result_reads') == 0 and
                        report.get('forecast_cipher_sha256') == reports[FREEZE].get('forecast_cipher_sha256'), HOLD)
                if candidate in (PUBLISH, SCORE):
                    sp.require(str(report.get('independent_readback_run_id')) == ids[READ] and
                        report.get('packet_sha256') == reports[READ].get('packet_sha256'), HOLD)
                if candidate == PUBLISH:
                    sp.require(report.get('state') in ('GORIONE_PUBLIC_UPDATED', 'GORIONE_PUBLIC_CURRENT') and
                               sp.sha(report.get('original_archive_commit')) and
                               end <= first_cutoff, 'HOLD_PUBLICATION_AFTER_CUTOFF')
                if candidate == SCORE:
                    sp.require(report.get('state') == 'GORIONE_PROSPECTIVE_SCORED' and
                               sp.sha(report.get('result_archive_commit')) and sp.sha(report.get('score_archive_commit')) and
                               _sha(report.get('result_revision_sha256')), HOLD)
        if mode in (SCORE, 'COMPLETE'):
            public_head = _branch(gh, 'state/keirin-public-forecasts')
            saved = sp.decode(_blob(gh, f'gorione/{day}.json', public_head, 200_000), 200_000, HOLD)
            ids_public = {row['race_id'] for row in saved['races']}
            sp.require(saved.get('schema') == PUBLIC_SCHEMA and saved.get('day') == day and
                saved.get('model_id') == 'gorione' and saved.get('model_sha256') == MODEL_SHA and
                saved.get('input_commit') == reports[BASE].get('source_archive_commit') and
                len(saved['races']) == len(ids_public) == reports[BASE]['forecast_races'] and
                len(ids_public) > 0 and ids_public <= originals.keys(), HOLD)
            if mode == SCORE:
                sp.require(now >= max(_time(originals[rid]['cutoff_at']) for rid in ids_public), 'WAIT_FINAL_CUTOFF')
                sp.require(ids_public <= results.keys() and all(
                    type(results[rid]) is list and bool(results[rid]) and
                    results[rid][-1].get('kind') == 'result' for rid in ids_public), 'WAIT_OFFICIAL_PUBLISHED_RESULTS')
        if mode == 'COMPLETE':
            return dict(decision, action=mode)
        _check_cipher(gh, root, index_head, day, registry)
        _check_cipher(gh, root, index_head, day, first_race)
        inputs = {'mode': mode, 'dossier_day': day}
        for common, field in ((BASE, 'dt_r1_blind_base_run'), (FREEZE, 'dt_r1_producer_run'), (READ, 'dt_r1_readback_run')):
            if common in ids:
                inputs[field] = ids[common]
        return dict(decision, action=mode, workflow=WORKFLOW, head_sha=head, inputs=inputs,
                    decision_key=_fingerprint({'day': day, 'mode': mode, 'ids': ids}))
    except sp.Hold as error:
        reason = str(error)
        return dict(decision, action='WAIT' if reason.startswith('WAIT_') else 'HOLD', reason=reason)
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError, zipfile.BadZipFile):
        return dict(decision, reason=HOLD)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    args = parser.parse_args()
    print(json.dumps(decide(sp.call_gh, day=args.day, now=datetime.now(timezone.utc)), sort_keys=True))


if __name__ == '__main__':
    main()
