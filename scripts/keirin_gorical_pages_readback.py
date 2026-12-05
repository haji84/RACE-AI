"""Verify an existing first GORICAL Pages deployment without writing to Pages."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
import json
from pathlib import Path
import re
from subprocess import SubprocessError
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from bs4 import BeautifulSoup

from race_ai.gorical.official import T15
from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, NoRedirect, only_named
from race_ai.keirin_note_feed import NoteFeedGit
from research.chatgpt_dt_r1.policy import checked_day, clock, digest
from scripts.keirin_gorical_pages_preview import _load_preview_reference
from scripts.keirin_public_site_results import JST


PUBLIC_SITE = 'https://haji84.github.io/RACE-AI/'
RELEASE_URLS = {'gorical/gorical.css': 'gorical/gorical.css', 'gorical/index.html': 'gorical/'}
MAXIMUM_BYTES = {'gorical/': 2 * 1024 * 1024, 'gorical/gorical.css': 512 * 1024, 'style.css': 512 * 1024}
DEPLOYMENT_PATH = 'dynamic/pages/pages-build-deployment'
REPOSITORY_ID = 1416489937


def _need(condition, reason):
    if not condition:
        raise ValueError('GORICAL_PAGES_LIVE_' + reason)


def _native_deployment(client, run_id):
    _need(type(run_id) is str and re.fullmatch('[1-9][0-9]{0,16}', run_id), 'DEPLOYMENT_ID')
    route = f'/actions/runs/{run_id}/attempts/1'
    run = client.json(route)
    head = run.get('head_sha')
    _need(run.get('id') == int(run_id) and run.get('run_attempt') == 1
          and run.get('path') == DEPLOYMENT_PATH and run.get('name') == 'pages build and deployment'
          and (run.get('head_branch'), run.get('event'), run.get('status'), run.get('conclusion')) ==
          ('gh-pages', 'dynamic', 'completed', 'success')
          and type(head) is str and re.fullmatch('[a-f0-9]{40}', head)
          and all(type(run.get(key)) is dict and run[key].get('id') == REPOSITORY_ID
                  for key in ('repository', 'head_repository')),
          'DEPLOYMENT')
    inventory = client.json(f'{route}/jobs?per_page=100')
    _need(type(inventory['jobs']) is list and 1 <= len(inventory['jobs']) == inventory['total_count'] <= 100,
          'DEPLOYMENT_INVENTORY')
    job = only_named(inventory['jobs'], 'deploy')
    _need(type(job.get('id')) is int and job['id'] > 0
          and (job.get('run_id'), job.get('run_attempt'), job.get('head_sha'), job.get('status'),
               job.get('conclusion')) == (int(run_id), 1, head, 'completed', 'success'), 'DEPLOYMENT_JOB')
    step = only_named(job['steps'], 'Deploy to GitHub Pages')
    released_at = clock(step['completed_at'])
    queued_at = clock(run['created_at'])
    _need((step.get('status'), step.get('conclusion')) == ('completed', 'success')
          and queued_at <= clock(job['started_at']) <= clock(step['started_at'])
          <= released_at <= clock(job['completed_at']), 'DEPLOYMENT_CLOCK')
    return head, job['id'], queued_at, released_at


def _release_rehearsal(preview):
    release = preview.get('release_rehearsal')
    _need(type(release) is dict, 'REHEARSAL')
    file_sha256 = release.get('file_sha256')
    _need(release.get('schema') == 'GORICAL_PAGES_RELEASE_REHEARSAL_V1'
          and release.get('published') is False
          and release.get('release_paths') == sorted(RELEASE_URLS)
          and type(file_sha256) is dict and file_sha256.keys() == RELEASE_URLS.keys()
          and release.get('base_tree') == release.get('restored_tree') != release.get('staged_tree')
          and type(release.get('rendered_races')) is int and release['rendered_races'] > 0
          and release['rendered_races'] == preview['display_view']['rendered_races']
          and release.get('snapshot_sha256') == preview['display_view']['snapshot_sha256']
          and preview.get('owner_display', {}).get('private_readback') is True
          and release.get('owner_file_manifest_sha256') == preview['owner_display']['file_manifest_sha256']
          and digest({key: value for key, value in release.items() if key != 'evidence_sha256'})
          == release.get('evidence_sha256'), 'REHEARSAL')
    identifiers = [release.get(key) for key in ('pages_base', 'base_tree', 'staged_tree')]
    hashes = [*file_sha256.values(), release.get('owner_file_manifest_sha256')]
    _need(all(type(value) is str and re.fullmatch('[a-f0-9]{40}', value) for value in identifiers)
          and all(type(value) is str and re.fullmatch('[a-f0-9]{64}', value) for value in hashes), 'REHEARSAL_DIGEST')
    return release


def _public_file(path):
    limit = MAXIMUM_BYTES[path]
    url = PUBLIC_SITE + path
    request = Request(url, headers={'User-Agent': 'RACE-AI-GORICAL-Pages-Readback/1',
                                    'Cache-Control': 'no-cache'}, method='GET')
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            _need(response.status == 200 and response.geturl() == url, 'PUBLIC_SITE')
            body = response.read(limit + 1)
    except HTTPError as error:
        raise ValueError(f'GORICAL_PAGES_LIVE_HTTP_{error.code}') from None
    _need(0 < len(body) <= limit, 'PUBLIC_BYTES')
    return body


def _first_cutoff(html, day, expected_count):
    races = BeautifulSoup(html.decode('utf-8'), 'html.parser').select('article.gp-race')
    ids, cutoff_times = set(), []
    for race in races:
        race_id = race.get('data-race-id', '')
        _need(re.fullmatch(day.replace('-', '') + r'[0-9]{4}', race_id) and race_id not in ids, 'RACE_ID')
        ids.add(race_id)
        clocks = {}
        for field in race.select('dl.gp-clocks > div'):
            label = field.select_one('dt')
            if label is not None and (name := label.get_text(strip=True)) in ('投票締切', '独立読戻し'):
                time_tag = field.select_one('dd > time[datetime]')
                _need(name not in clocks and time_tag is not None, 'CUTOFF_CLOCK')
                clocks[name] = clock(time_tag['datetime'])
        _need(set(clocks) == {'投票締切', '独立読戻し'}, 'CUTOFF_CLOCK')
        cutoff, origin = clocks['投票締切'], clocks['独立読戻し']
        _need(cutoff.astimezone(JST).date().isoformat() == day and origin <= cutoff - T15, 'ORIGIN_CLOCK')
        cutoff_times.append(cutoff)
    _need(len(cutoff_times) == expected_count, 'RACE_COUNT')
    return min(cutoff_times)


def verify_live_release(repo, day, preview_run, deployment_run, *, client=None, fetch_page=None, now=None):
    """Bind a live readback to the rehearsed candidate and a native deployment."""
    checked_day(day)
    git = NoteFeedGit(repo)
    code = git.run(['rev-parse', '--verify', 'HEAD']).decode().strip()
    logged_at, preview, preview_job = _load_preview_reference(repo, preview_run, day, code)
    release = _release_rehearsal(preview)
    head, deploy_job, queued_at, deployed_at = _native_deployment(
        client if client is not None else GitHubEvidenceClient(), deployment_run)
    commit = git.run(['--no-replace-objects', 'show', '--no-patch', '--format=%H %P %T', head]).decode()
    _need(commit.split() == [head, release['pages_base'], release['staged_tree']], 'GIT_TREE')
    _need(logged_at <= queued_at, 'PREVIEW_CLOCK')

    fetch = fetch_page or _public_file
    files = {name: fetch(path) for name, path in RELEASE_URLS.items()}
    hashes = {name: sha256(body).hexdigest() for name, body in files.items()}
    _need(hashes == release['file_sha256'], 'PUBLIC_BYTES')
    shared = sha256(fetch('style.css')).hexdigest()
    _need(digest(hashes | {'style.css': shared}) == release['owner_file_manifest_sha256'], 'PUBLIC_BYTES')
    read_at = clock((now() if now is not None else datetime.now(timezone.utc)).isoformat())
    cutoff = _first_cutoff(files['gorical/index.html'], day, release['rendered_races'])
    _need(deployed_at <= read_at < cutoff, 'CUTOFF')
    return dict(schema='GORICAL_PAGES_LIVE_READBACK_V1', day=day, preview_run=int(preview_run),
                preview_job=preview_job, deployment_run=int(deployment_run), deployment_job=deploy_job,
                pages_commit=head, pages_base=release['pages_base'], pages_tree=release['staged_tree'],
                snapshot_sha256=release['snapshot_sha256'], file_sha256=hashes, shared_css_sha256=shared,
                rendered_races=release['rendered_races'], deployed_at=deployed_at.isoformat(),
                readback_at=read_at.isoformat(), first_official_cutoff_at=cutoff.isoformat(),
                t15_at=(cutoff - T15).isoformat(), readback_before_t15=read_at < cutoff - T15, published=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    parser.add_argument('--preview-run', required=True)
    parser.add_argument('--deployment-run', required=True)
    args = parser.parse_args(argv)
    try:
        result = verify_live_release(Path.cwd(), args.day, args.preview_run, args.deployment_run)
    except (KeyError, TypeError, ValueError, OSError, SubprocessError, HTTPException) as error:
        reason = str(error)
        allowed = r'(GORICAL_PAGES_(?:LIVE|DISPLAY)_[A-Z0-9_]+|GITHUB_EVIDENCE_[A-Z0-9_]+)'
        print(json.dumps(dict(state='GORICAL_PAGES_LIVE_READBACK_HELD',
                              reason=reason if re.fullmatch(allowed, reason) else 'GORICAL_PAGES_LIVE_UNAVAILABLE')))
        return 2
    print(json.dumps(dict(result, evidence_sha256=digest(result)), sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
