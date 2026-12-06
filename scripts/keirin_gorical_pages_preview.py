"""Render a read-only GORICAL proof on the existing Pages stylesheet."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
from shutil import which
from subprocess import SubprocessError
import sys
from tempfile import TemporaryDirectory

from race_ai.gorical.origin import WORKFLOW as P1_WORKFLOW, require_source_ready_dispatch
from race_ai.gorical.publication import checked_packet
from research.chatgpt_dt_r1.policy import checked_day, clock, digest
from scripts.keirin_public_site_results import JST, VENUE_NAMES

WORKFLOW = '.github/workflows/keirin-gorical-pages-preview.yml'
_DISPLAY_STEP = 'Render the independently verified forecasts in a private temporary Pages tree'
MAX_ODDS_AGE = timedelta(minutes=10)
_ODDS_HISTORY_LIMIT = 8
REPOSITORY = 'haji84/RACE-AI'
RUNTIME = {
    'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': REPOSITORY, 'GITHUB_REPOSITORY_ID': '1416489937',
    'GITHUB_REF': 'refs/heads/main', 'GITHUB_REF_PROTECTED': 'true', 'GITHUB_JOB': 'preview',
    'GITHUB_WORKFLOW_REF': f'{REPOSITORY}/{WORKFLOW}@refs/heads/main',
}
SCORE_RUNTIME = dict(RUNTIME, GITHUB_JOB='pages-refresh',
                     GITHUB_WORKFLOW_REF=f'{REPOSITORY}/.github/workflows/keirin-gorical-score.yml@refs/heads/main')
P1_RUNTIME = dict(RUNTIME, GITHUB_JOB='pages-preview', GITHUB_WORKFLOW_REF=f'{REPOSITORY}/{P1_WORKFLOW}@refs/heads/main')


def _local_time(value):
    return clock(value).astimezone(JST)


def _time_tag(value, *, with_day=False):
    stamp = _local_time(value)
    fmt = '%Y/%m/%d %H:%M:%S' if with_day else '%H:%M'
    return f'<time datetime="{escape(value, quote=True)}">{stamp.strftime(fmt)}</time>'


def _odds_markets(row, quote_row, at, cutoff_witness=None):
    if quote_row is None or row['starter_cars'] != quote_row['starter_cars']:
        return {}
    cutoff = clock(row['cutoff_at'])
    market_cutoff = clock(quote_row['cutoff_at'])
    if market_cutoff != cutoff and (cutoff_witness is None or cutoff_witness[0] != market_cutoff
                                    or market_cutoff > cutoff):
        return {}
    roster_at = cutoff_witness[1] if market_cutoff < cutoff else None
    usable = {}
    for key, market in quote_row['markets'].items():
        observed = clock(market['observed_at'])
        stamp = market['source_at'] or market['observed_at']
        priced_at = clock(stamp)
        if observed > at or (roster_at is not None and priced_at < roster_at):
            continue
        if market['state'] == 'final' and cutoff <= priced_at <= at:
            usable[key] = market['quotes'], stamp, '確定'
        elif market['state'] == 'open' and at < market_cutoff and priced_at >= at - MAX_ODDS_AGE:
            usable[key] = market['quotes'], stamp, '現在' if market['source_at'] else '取得'
    return usable


def _tickets(title, selected, market, *, show_odds=True, confidence=None):
    items, shown = [], 0
    quotes, stamp, label = market if market is not None else ({}, None, None)
    for index, ticket in enumerate(selected):
        price = quotes.get(ticket)
        shown += show_odds and price is not None
        details = ''
        if show_odds:
            details = (f'<span class="gp-price">{price:g}倍</span>' if price is not None
                       else '<span class="gp-odds-missing">オッズ未取得</span>')
        main = '<span class="gp-main-ticket">本命</span> ' if confidence is not None and index == 0 else ''
        items.append(f'<li><strong>{main}{escape(ticket.replace("-", "–"))}</strong>{details}</li>')
    quote_time = (f'<p class="gp-market-time">オッズ {_time_tag(stamp)} {label}</p>'
                  if shown else '')
    evidence = ''
    if confidence is not None:
        evidence = (
            '<p class="gp-market-time" data-confidence="UNCALIBRATED">未校正の推定確率 '
            f'本命 {confidence["main_probability"]:.1%} ／ 全{len(selected)}点 {confidence["selected_probability"]:.1%}'
            f'（試行誤差の目安 {confidence["selected_mc_standard_error"] * 100:.1f}ポイント）</p>'
        )
    return f'<section class="gp-market"><h4>{title}</h4>{evidence}{quote_time}<ol>{"".join(items)}</ol></section>', shown


def _render_race(row, quotes, at, market_cutoff=None, *, release_candidate=False):
    race_id = row['race_id']
    selection = row.get('ticket_selection')
    open_race = at < clock(row['cutoff_at'])
    status = {'PENDING': '結果待ち', 'HELD': '公式結果の確認中', 'VERIFIED': '公式結果'}
    title = status[row['result_status']]
    if row['result_top3'] is not None:
        order = '–'.join(str(car) for car in row['result_top3'])
        outcome_text = f'<strong>{order}</strong>'
        trifecta = order.replace('–', '-') in row['trifecta']
        exacta = '-'.join(map(str, row['result_top3'][:2])) in row['exacta']
        if selection is not None:
            main_hit = order.replace('–', '-') == row['trifecta'][0]
            outcome_text += f'<span>本命 {"的中" if main_hit else "不的中"}</span>'
        outcome_text += f'<span>三連単 {"的中" if trifecta else "不的中"} · 二車単 {"的中" if exacta else "不的中"}</span>'
    else:
        outcome_text = ''
    show_odds = release_candidate or 'first_display_at' not in row
    title_trifecta = f'三連単 {len(row["trifecta"])}点' if selection is not None else '三連単 上位4点'
    t3, n3 = _tickets(title_trifecta, row['trifecta'], quotes.get('3t'),
                      show_odds=show_odds, confidence=selection['confidence'] if selection is not None else None)
    t2, n2 = _tickets('二車単 上位2点', row['exacta'], quotes.get('2t'), show_odds=show_odds)
    display_clock_label = '表示版の生成時刻' if release_candidate else '初回表示時刻'
    first_display = (f"\n    <div><dt>{display_clock_label}</dt><dd>{_time_tag(row['first_display_at'])}</dd></div>"
                     if 'first_display_at' in row else '')
    odds_cutoff = (f'\n    <div><dt>オッズ表示の締切</dt><dd>{_time_tag(market_cutoff.isoformat())}</dd></div>'
                   if market_cutoff is not None and (n3 or n2) else '')
    html = f"""<article class="gp-race" data-race-id="{escape(race_id)}">
  <header class="gp-race-head"><h3>第{int(race_id[-2:])}レース</h3><span>{'締切前' if open_race else '締切済み'}</span></header>
  <dl class="gp-clocks">
    <div><dt>投票締切</dt><dd>{_time_tag(row['cutoff_at'])}</dd></div>
    <div><dt>独立読戻し</dt><dd>{_time_tag(row['verified_at'])}</dd></div>{first_display}{odds_cutoff}
  </dl>
  <div class="gp-tickets">{t3}{t2}</div>
  <div class="gp-result" data-result-state="{row['result_status']}">{title}{outcome_text}</div>
  <p class="gp-version">モデル <code>{escape(row['model_version'])}</code></p>
</article>"""
    return html, n3 + n2


def render_preview(packet, book=None, *, cutoff_witnesses=None):
    return _render_page(checked_packet(packet), book, cutoff_witnesses=cutoff_witnesses)


def _render_page(packet, book, *, display=False, release_candidate=False, cutoff_witnesses=None):
    at = clock(packet['published_at' if display else 'observed_at'])
    odds_by_race = {}
    if book is not None:
        from race_ai import keirin_public_live_odds as live

        book = live.checked(book)
        if book['day'] == packet['day'] and clock(book['published_at']) <= at:
            odds_by_race = {row['race_id']: row for row in book['races']}
    groups = defaultdict(list)
    quoted = results = 0
    for row in packet['races']:
        rid = row['race_id']
        witness = (cutoff_witnesses or {}).get(rid)
        quotes = _odds_markets(row, odds_by_race.get(rid), at, witness)
        card, count = _render_race(row, quotes, at, witness[0] if witness else None, release_candidate=release_candidate)
        groups[rid[8:10]].append(card)
        quoted += count
        results += row['result_status'] == 'VERIFIED'
    nav, sections = [], []
    for venue, cards in groups.items():
        name = escape(VENUE_NAMES.get(venue, f'場コード {venue}'))
        heading = f'venue-{venue}'
        nav.append(f'<a href="#{heading}">{name}</a>')
        sections.append(f'<section class="gp-venue" aria-labelledby="{heading}">'
                        f'<h2 id="{heading}">{name}</h2><div class="gp-races">{"".join(cards)}</div></section>')
    venue_nav = f'<nav class="gp-venues" aria-label="開催場">{"".join(nav)}</nav>' if nav else ''
    cards = ''.join(sections) if sections else '<p class="gp-empty">確認済みの予想はありません。</p>'
    odds_footer = ''
    if release_candidate or not display:
        odds_footer = '\n      <p>オッズは取得できた時点の表示です。予想と結果の照合は研究用に集計します。</p>'
    label = '表示用ドライラン' if display else '公開前プレビュー'
    if release_candidate:
        label = '先行版'
    html = f"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="robots" content="noindex,nofollow">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'self'; base-uri 'none'; form-action 'none'">
  <title>GORICAL 競輪予想 | RACE AI</title>
  <link rel="stylesheet" href="../style.css">
  <link rel="stylesheet" href="./gorical.css">
</head>
<body class="gp-body">
  <a class="skip-link" href="#gorical-main">本文に移動</a>
  <header class="gp-hero">
    <div class="gp-wrap">
      <a class="gp-back" href="https://haji84.github.io/RACE-AI/#keirin-public">← 競輪の公開予想</a>
      <p class="gp-mode">{label}</p>
      <h1>GORICAL 競輪予想</h1>
      <p>締切15分前までに、別ランナーで原本の読戻しを確認した予想です。</p>
    </div>
  </header>
  <main class="gp-wrap gp-main" id="gorical-main">
    <div class="gp-summary-head">
      <h2><time datetime="{packet['day']}">{packet['day']}</time> の開催</h2>
      <p>確認時刻 {_time_tag(packet['observed_at'], with_day=True)} JST</p>
    </div>
    <dl class="gp-counts" aria-label="掲載データ">
      <div><dt>公式出走原本</dt><dd>{packet['official_originals']}</dd></div>
      <div><dt>確認済み予想</dt><dd>{len(packet['races'])}</dd></div>
      <div><dt>公式結果確認</dt><dd>{results}</dd></div>
    </dl>
    {venue_nav}
    {cards}
    <footer class="gp-footer">{odds_footer}
      <a href="https://github.com/haji84/RACE-AI/issues/611">GORICALの検証記録</a>
    </footer>
  </main>
</body>
</html>
"""
    return html, dict(rendered_races=len(packet['races']), rendered_quotes=quoted, rendered_results=results)


def stage_preview(repo, out, packet, book, *, cutoff_witnesses=None):
    """Build the Pages subtree without deploying it or retaining forecast JSON."""
    return _stage_page(repo, out, packet, book, cutoff_witnesses=cutoff_witnesses)


def _stage_page(repo, out, packet, book, *, display=False, release_candidate=False, cutoff_witnesses=None):
    from bs4 import BeautifulSoup

    if out.is_symlink() or not out.is_dir() or any(out.iterdir()):
        raise ValueError('GORICAL_PAGES_EMPTY_TARGET_REQUIRED')
    html, counts = (_render_page(packet, book, display=True, release_candidate=release_candidate,
                                 cutoff_witnesses=cutoff_witnesses) if display
                    else render_preview(packet, book, cutoff_witnesses=cutoff_witnesses))
    source = BeautifulSoup(html, 'html.parser')
    site = BeautifulSoup((repo / 'web' / 'index.html').read_bytes(), 'html.parser')
    if site.find(id='page-keirin-public') is None:
        raise ValueError('GORICAL_PAGES_EXISTING_VIEW_REQUIRED')
    if (sorted(node['data-race-id'] for node in source.select('article[data-race-id]'))
            != sorted(row['race_id'] for row in packet['races'])
            or len(source.select('.gp-price')) != counts['rendered_quotes']
            or len(source.select('.gp-result[data-result-state="VERIFIED"]')) != counts['rendered_results']
            or source.find('script') is not None):
        raise ValueError('GORICAL_PAGES_RENDER_MISMATCH')
    files = {
        'style.css': (repo / 'web' / 'style.css').read_bytes(),
        'gorical/gorical.css': (repo / 'web' / 'gorical-preview.css').read_bytes(),
        'gorical/index.html': html.encode('utf-8'),
    }
    (out / 'gorical').mkdir()
    for relative, body in files.items():
        (out / relative).write_bytes(body)
    if display and any((out / relative).read_bytes() != body for relative, body in files.items()):
        raise ValueError('GORICAL_PAGES_DISPLAY_VIEW_READBACK')
    return dict(counts, rendered_files=len(files), pages_path='gorical/index.html',
                html_sha256=sha256(files['gorical/index.html']).hexdigest(),
                packet_sha256=digest(packet), published=False)


def _stage_display_view(repo, out, snapshot, snapshot_sha):
    from race_ai.gorical.publication import checked_display_snapshot
    from race_ai.keirin_note_view import canonical

    snapshot = checked_display_snapshot(snapshot)
    if sha256(canonical(snapshot) + b'\n').hexdigest() != snapshot_sha:
        raise ValueError('GORICAL_PAGES_DISPLAY_VIEW_SNAPSHOT')
    report = _stage_page(repo, out, snapshot, None, display=True)
    return dict(snapshot_sha256=snapshot_sha, **{key: report[key] for key in (
        'html_sha256', 'rendered_races', 'rendered_results')})


def _load_display_reference(repo, run_id, day, code_sha):
    _, proof, job_id = _load_preview_reference(repo, run_id, day, code_sha)
    return dict(proof['display_dry_run'], run_id=int(run_id), job_id=job_id)


def _load_preview_reference(repo, run_id, day, code_sha):
    from race_ai.keirin_github_evidence_client import GitHubEvidenceClient, only_named
    from race_ai.gorical.publication import display_snapshot_path

    if not re.fullmatch(r'[1-9][0-9]{0,16}', run_id):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_RUN')
    client = GitHubEvidenceClient()
    route = f'/actions/runs/{run_id}'
    run = client.json(f'{route}/attempts/1')
    repo_id = int(RUNTIME['GITHUB_REPOSITORY_ID'])
    head = run.get('head_sha', '')
    if (run.get('id') != int(run_id) or run.get('run_attempt') != 1 or run.get('path') != WORKFLOW
            or run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main'
            or (run.get('status'), run.get('conclusion')) != ('completed', 'success')
            or any(type(run.get(key)) is not dict or run[key].get('id') != repo_id
                   for key in ('repository', 'head_repository'))
            or type(head) is not str or not re.fullmatch(r'[a-f0-9]{40}', head)
            or not _is_ancestor(repo, head, code_sha)):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_RUN')
    inventory = client.json(f'{route}/attempts/1/jobs?per_page=100')
    jobs = inventory['jobs']
    if not 1 <= len(jobs) == inventory['total_count'] <= 100:
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_JOB')
    job = only_named(jobs, 'preview')
    if (type(job.get('id')) is not int or job['id'] < 1
            or (job.get('run_id'), job.get('run_attempt'), job.get('head_sha'), job.get('status'),
                job.get('conclusion')) != (int(run_id), 1, head, 'completed', 'success')):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_JOB')
    step = only_named(job['steps'], _DISPLAY_STEP)
    if (step.get('status'), step.get('conclusion')) != ('completed', 'success'):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_JOB')
    logged, proof = _display_reference_proof(client.job_log(str(job['id'])))
    dry = proof['display_dry_run']
    if (proof.get('day') != day or proof.get('code_sha') != head or proof.get('published') is not False
            or proof.get('display_hold') is not None or proof.get('display_reference') is not None
            or proof.get('archive_commit') != dry.get('archive_commit')
            or proof.get('packet_sha256') != dry.get('preview_packet_sha256')
            or dry.get('schema') != 'GORICAL_DISPLAY_DRY_RUN_V1' or dry.get('published') is not False
            or dry.get('snapshot_path') != display_snapshot_path(day)
            or dry.get('exact_readback') is not True or dry.get('exact_retry') is not True
            or type(dry.get('eligible_races')) is not int or dry['eligible_races'] < 1
            or proof['display_view'].get('snapshot_sha256') != dry.get('snapshot_sha256')
            or proof['display_view'].get('rendered_races') != dry['eligible_races']
            or digest({key: val for key, val in dry.items() if key != 'evidence_sha256'}) != dry.get('evidence_sha256')):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_RECEIPT')
    observed, staged = clock(dry['observed_at']), clock(dry['proposed_publication_at'])
    # The job API records seconds, while the Python receipt and the log record subseconds.
    if not (observed <= staged <= logged and clock(job['started_at']) <= clock(step['started_at'])
            <= observed.replace(microsecond=0) <= logged.replace(microsecond=0)
            <= clock(step['completed_at']) <= clock(job['completed_at'])):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_CLOCK')
    return logged, proof, job['id']


def _display_reference_proof(log):
    from race_ai.keirin_public_forecasts import _json

    results = []
    for line in log.decode('utf-8', errors='replace').splitlines():
        stamp, _, payload = line.partition(' ')
        if not stamp.endswith('Z') or not payload.startswith('{"'):
            continue
        try:
            row = _json(payload.encode('utf-8'))
            logged = clock(stamp)
        except ValueError:
            continue
        if type(row) is dict and row.get('schema') == 'GORICAL_PAGES_PREVIEW_PROOF_V1':
            results.append((logged, row))
    if len(results) != 1:
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_RECEIPT')
    return results[0]


def _restore_display_reference(repo, day, pin, secret, reference):
    from race_ai.gorical.publication import build_preview_packet, project_display_snapshot
    from race_ai.keirin_note_view import canonical

    archive = _read_pin(repo, reference['archive_commit'], pin)
    before = build_preview_packet(repo, day, archive, secret, at=clock(reference['observed_at']))
    if digest(before) != reference['preview_packet_sha256']:
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_PACKET')
    snapshot = project_display_snapshot(before, publication_at=clock(reference['proposed_publication_at']))
    if (sha256(canonical(snapshot) + b'\n').hexdigest() != reference['snapshot_sha256']
            or len(snapshot['races']) != reference['eligible_races']):
        raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_SNAPSHOT')
    return snapshot


def _stage_display_dry_run(repo, runner_temp, packet, preview_packet_sha, *, publication_at, previous=None,
                           publication_base=None, book=None, cutoff_witnesses=None, browser_executable=None,
                           owner_release=None):
    """Stage and verify display bytes in a private directory outside the HTML tree."""
    from race_ai.gorical.publication import checked_display_snapshot, display_snapshot_path, project_display_snapshot
    from race_ai.keirin_note_view import canonical

    if digest(packet) != preview_packet_sha:
        raise ValueError('GORICAL_PAGES_DISPLAY_PREVIEW_BINDING')
    snapshot = project_display_snapshot(
        packet, publication_at=publication_at, previous=previous,
        is_archive_ancestor=lambda older, newer: _is_ancestor(repo, older, newer))
    relative = display_snapshot_path(snapshot['day'])
    raw = canonical(snapshot) + b'\n'
    with TemporaryDirectory(prefix='gorical-display-dry-run-', dir=runner_temp) as directory:
        root = Path(directory)
        data = root / relative
        data.parent.mkdir()
        data.write_bytes(raw)
        readback = data.read_bytes()
        if raw != readback:
            raise ValueError('GORICAL_PAGES_DISPLAY_SNAPSHOT_READBACK')
        retained_snapshot = checked_display_snapshot(json.loads(readback))
        if retained_snapshot != snapshot:
            raise ValueError('GORICAL_PAGES_DISPLAY_SNAPSHOT_READBACK')
        retry = project_display_snapshot(packet, publication_at=publication_at, previous=retained_snapshot)
        if canonical(retry) + b'\n' != readback:
            raise ValueError('GORICAL_PAGES_DISPLAY_RETRY_CHANGED')

        included = {row['race_id'] for row in snapshot['races']}
        receipt = dict(schema='GORICAL_DISPLAY_DRY_RUN_V1', snapshot_path=relative,
                       archive_commit=snapshot['archive_commit'], observed_at=snapshot['observed_at'],
                       proposed_publication_at=snapshot['published_at'], preview_packet_sha256=preview_packet_sha,
                       snapshot_sha256=sha256(readback).hexdigest(), eligible_races=len(included),
                       late_first_display_races=len(packet['races']) - len(included),
                       verified_historical_results_held=sum(row['result_status'] == 'VERIFIED'
                           and row['race_id'] not in included for row in packet['races']),
                       exact_readback=True, exact_retry=True, published=False)
        receipt['evidence_sha256'] = digest(receipt)
        receipt_path = root / 'display-receipt.json'
        encoded = canonical(receipt) + b'\n'
        receipt_path.write_bytes(encoded)
        retained = receipt_path.read_bytes()
        if retained != encoded or json.loads(retained) != receipt:
            raise ValueError('GORICAL_PAGES_DISPLAY_RECEIPT_READBACK')
        out = root / 'display-view'
        out.mkdir()
        view = _stage_display_view(repo, out, retained_snapshot, receipt['snapshot_sha256'])
        if publication_base is not None:
            from race_ai.gorical.pages_release import rehearse_first_release

            races = retained_snapshot['races']
            if not races or any('ticket_selection' not in row for row in races):
                raise ValueError('GORICAL_PAGES_RELEASE_VARIABLE_FORECAST_REQUIRED')
            candidate = root / 'release-view'
            candidate.mkdir()
            rendered = _stage_page(repo, candidate, retained_snapshot, book, display=True, release_candidate=True,
                                   cutoff_witnesses=cutoff_witnesses)
            proof = rehearse_first_release(repo, candidate, publication_base)
            proof.update(snapshot_sha256=receipt['snapshot_sha256'],
                         **{key: rendered[key] for key in ('rendered_races', 'rendered_results', 'rendered_quotes')})
            if browser_executable is not None:
                from race_ai.gorical.pages_browser import verify_preview_in_browser

                view['browser_verification'] = verify_preview_in_browser(candidate, rendered, browser_executable)
            if owner_release is not None:
                from race_ai.gorical.owner_display import seal_preview, write_bundle
                from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

                context, secret = owner_release
                sealed, owner = seal_preview(candidate, rendered | context, (repo / OWNER_PUBLIC_KEY).read_bytes(), secret)
                shared_sha256 = sha256((candidate / 'style.css').read_bytes()).hexdigest()
                manifest = digest(proof['file_sha256'] | {'style.css': shared_sha256})
                if owner['file_manifest_sha256'] != manifest:
                    raise ValueError('GORICAL_PAGES_RELEASE_OWNER_MANIFEST')
                write_bundle(runner_temp, sealed)
                view['owner_display'] = owner
                proof['owner_file_manifest_sha256'] = manifest
            view['release_rehearsal'] = dict(proof, evidence_sha256=digest(proof))
        return receipt, view


def _odds_snapshot(repo, day, *, at=None):
    """Read the latest odds, bounded by the preview time when supplied."""
    from race_ai import keirin_public_live_odds as live
    from race_ai.keirin_public_forecasts import PublicForecastGit

    path = f'live-odds/{day}.json'
    try:
        store = PublicForecastGit(repo)
        pin = store.head()
        if pin is None:
            return None, None
        store.fetch(pin)
        raw = store.read_previous(pin, path)
        if raw is None:
            return pin, None
        book = live.checked(json.loads(raw))
        if book['day'] != day:
            return None, None
        if at is None or clock(book['published_at']) <= at:
            return pin, book

        # Read the state immediately preceding each odds update so its
        # racecard and roster files come from the same retained revision.
        history = store.run(['--no-replace-objects', 'log', '--first-parent', '--format=%P',
                             f'--max-count={_ODDS_HISTORY_LIMIT}', pin, '--', path])
        for parents in history.decode().splitlines():
            older = parents.partition(' ')[0]
            if not re.fullmatch(r'[a-f0-9]{40}', older):
                break
            raw = store.read_previous(older, path)
            if raw is None:
                break
            book = live.checked(json.loads(raw))
            if book['day'] != day:
                break
            if clock(book['published_at']) <= at:
                return older, book
    except (OSError, SubprocessError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return None, None


def _retained_odds_clocks(repo, odds_pin, book, packet, starter_witnesses):
    """Prove distinct official and market clocks from one retained public revision."""
    day, at = packet['day'], clock(packet['observed_at'])
    if not starter_witnesses or book['day'] != day or clock(book['published_at']) > at:
        return {}
    candidates = {row['race_id']: row for row in book['races']}
    earlier = [(row, candidates[row['race_id']]) for row in packet['races']
               if row['race_id'] in starter_witnesses and row['race_id'] in candidates
               and clock(candidates[row['race_id']]['cutoff_at']) < clock(row['cutoff_at'])]
    if not earlier:
        return {}

    from race_ai import keirin_public_forecasts as public
    from scripts.keirin_publish_racecard_forecasts import checked as checked_cards
    from scripts.keirin_public_rider_projection import _checked_starters

    try:
        store = public.PublicForecastGit(repo)
        documents = []
        for lane, checked in (('forecasts', public.checked), ('starters', _checked_starters),
                              ('racecard-forecasts', checked_cards)):
            raw = store.read_previous(odds_pin, f'{lane}/{day}.json')
            if raw is None:
                return {}
            document = checked(json.loads(raw))
            if document['day'] != day or clock(document['published_at']) > at:
                return {}
            documents.append({row['race_id']: row for row in document['races']})
    except (OSError, SubprocessError, ValueError, KeyError, TypeError, OverflowError):
        return {}
    forecasts, starters, cards = documents

    confirmed = {}
    for row, market in earlier:
        rid, cars = row['race_id'], row['starter_cars']
        if rid not in forecasts or rid not in starters or rid not in cards:
            continue
        registration, roster, card = forecasts[rid], starters[rid], cards[rid]
        if registration['status'] != 'saved' or 'source_at' not in roster:
            continue
        market_cutoff = clock(market['cutoff_at'])
        if (clock(row['cutoff_at']) != clock(registration['cutoff_at'])
                or market_cutoff != clock(card['cutoff_at'])
                or cars != market['starter_cars'] or cars != card['starter_cars']):
            continue
        pairs = sorted((rider['number'], rider['registration']) for rider in roster['riders'])
        source_at = clock(roster['source_at'])
        expected_at, identity = starter_witnesses[rid]
        if [car for car, _ in pairs] == cars and digest(pairs) == identity and source_at == expected_at:
            confirmed[rid] = market_cutoff, source_at
    return confirmed


def _retry_notification_day(repo, pin, run_id, code_sha, witnesses):
    from race_ai.gorical.origin import _shadow_bundle, _verified_rows
    from race_ai.gorical.shadow_archive import _run_manifest_path, verify_day_records
    from race_ai.keirin_nationwide_cipher_history import read_blob_bytes

    source = witnesses['producer']['run']
    reader = witnesses['readback']['run']
    if (source['id'] == reader['id'] or reader['id'] != int(run_id)
            or reader['head_sha'] != code_sha or reader['event'] != 'workflow_dispatch'):
        raise ValueError('GORICAL_PAGES_UPSTREAM_RUN_MISMATCH')
    original_run = str(source['id'])
    manifest = read_blob_bytes(repo, pin, _run_manifest_path(original_run), max_bytes=16_384)
    if manifest is None:
        raise ValueError('GORICAL_PAGES_UPSTREAM_ORIGIN_REQUIRED')
    packet = json.loads(manifest)
    if packet['run_id'] != original_run or packet['code_commit'] != source['head_sha']:
        raise ValueError('GORICAL_PAGES_UPSTREAM_RUN_MISMATCH')
    day = checked_day(packet['day_jst']).isoformat()
    slots = tuple(_verified_rows(_shadow_bundle(witnesses['readback'], 'readback'), 'readback'))
    expected = dict(run_id=run_id, attempt=reader['run_attempt'], code_sha=code_sha)
    admitted = verify_day_records(repo, pin, day, holds=Counter(), slots=slots)
    if not any(proof.get('readback_retry') == expected for _, _, proof in admitted):
        raise ValueError('GORICAL_PAGES_UPSTREAM_ORIGIN_REQUIRED')
    return day


def _notification_day(repo, pin, run_id, code_sha, *, required_event=None):
    from race_ai.keirin_nationwide_cipher_history import read_blob_bytes
    from race_ai.gorical.shadow_archive import PREFIX, _run_manifest_path

    if not re.fullmatch(r'[a-f0-9]{40}', code_sha):
        raise ValueError('GORICAL_PAGES_UPSTREAM_CODE_REQUIRED')
    manifest = read_blob_bytes(repo, pin, _run_manifest_path(run_id), max_bytes=16_384)
    proof = read_blob_bytes(repo, pin, f'{PREFIX}/runs/{run_id}.github-origin.json', max_bytes=131_072)
    if proof is None:
        raise ValueError('GORICAL_PAGES_UPSTREAM_ORIGIN_REQUIRED')
    from race_ai.gorical.origin import restore_server_evidence

    witnesses = restore_server_evidence(json.loads(proof))
    if manifest is None:
        if required_event is not None:
            raise ValueError('GORICAL_PAGES_UPSTREAM_ORIGIN_REQUIRED')
        return _retry_notification_day(repo, pin, run_id, code_sha, witnesses)
    packet = json.loads(manifest)
    if (packet['run_id'] != run_id or packet['code_commit'] != code_sha
            or any(item['run']['id'] != int(run_id) or item['run']['head_sha'] != code_sha
                   or required_event is not None and item['run']['event'] != required_event
                   for item in witnesses.values())):
        raise ValueError('GORICAL_PAGES_UPSTREAM_RUN_MISMATCH')
    return checked_day(packet['day_jst']).isoformat()


def _is_ancestor(repo, older, newer):
    from race_ai.keirin_nationwide_cipher_history import _cmd

    return _cmd(repo, '--no-replace-objects', 'merge-base', '--is-ancestor', older, newer, okay=True)[0] == 0


def _read_pin(repo, pin, current):
    if type(pin) is not str or not re.fullmatch(r'[a-f0-9]{40}', pin) or not _is_ancestor(repo, pin, current):
        raise ValueError('GORICAL_PAGES_OFFICIAL_PIN_INVALID')
    return pin


def _require_owner_result_rendered(folder, packet, witness, expected_results):
    from bs4 import BeautifulSoup

    race_id, status = witness.get('race_id'), witness.get('status')
    rows = [row for row in packet['races'] if row['race_id'] == race_id]
    if (len(rows) != 1 or status not in ('HELD', 'VERIFIED') or rows[0]['result_status'] != status
            or (expected_results == 0 and status != 'HELD')):
        raise ValueError('GORICAL_PAGES_OWNER_RESULT_RENDER')
    source = BeautifulSoup((folder / 'gorical' / 'index.html').read_bytes(), 'html.parser')
    articles = source.find_all('article', attrs={'data-race-id': race_id})
    outcomes = articles[0].select('.gp-result') if len(articles) == 1 else []
    if len(outcomes) != 1 or outcomes[0].get('data-result-state') != status:
        raise ValueError('GORICAL_PAGES_OWNER_RESULT_RENDER')
    result = outcomes[0].find('strong')
    if status == 'VERIFIED':
        expected = '–'.join(str(car) for car in rows[0]['result_top3'])
        if result is None or result.get_text() != expected:
            raise ValueError('GORICAL_PAGES_OWNER_RESULT_RENDER')
    elif result is not None or outcomes[0].get_text(strip=True) != '公式結果の確認中':
        raise ValueError('GORICAL_PAGES_OWNER_RESULT_RENDER')


def _render_report(repo, day, pin, secret, at, code_sha, *, browser_executable=None, display_dry_run=False,
                   allow_display_hold=False, display_reference=None, owner_display_bundle=False,
                   expected_results=None, owner_result_sha256=None, publication_base=None):
    from race_ai.gorical.publication import build_preview_packet

    if owner_result_sha256 is not None and (not owner_display_bundle or at is None or type(expected_results) is not int):
        raise ValueError('GORICAL_PAGES_SCORE_OWNER_RESULT_INPUT')
    odds_pin, book = _odds_snapshot(repo, day, at=at)
    if at is None:
        at = datetime.now(timezone.utc)
    witnesses, coverage = {}, {}
    preview_args = {'starter_witnesses': witnesses} if book is not None else {}
    preview_args['forecast_coverage'] = coverage
    owner_witness = None
    if owner_result_sha256 is not None:
        owner_witness = {}
        preview_args.update(owner_result_sha256=owner_result_sha256, owner_result_witness=owner_witness)
    packet = build_preview_packet(repo, day, pin, secret, at=at, **preview_args)
    cutoff_witnesses = _retained_odds_clocks(repo, odds_pin, book, packet, witnesses) if witnesses else {}
    runner_temp = Path(os.environ['RUNNER_TEMP']).resolve()
    if runner_temp.is_relative_to(repo):
        raise ValueError('GORICAL_PAGES_PRIVATE_TEMP_REQUIRED')
    context = dict(schema='GORICAL_PAGES_PREVIEW_PROOF_V1', day=day, code_sha=code_sha,
                   archive_commit=pin, odds_commit=odds_pin, observed_at=packet['observed_at'],
                   official_originals=packet['official_originals'], holds=packet['holds'],
                   forecast_coverage=coverage)
    bundle = None
    with TemporaryDirectory(prefix='gorical-pages-preview-', dir=runner_temp) as folder:
        report = stage_preview(repo, Path(folder), packet, book, cutoff_witnesses=cutoff_witnesses)
        if expected_results is not None and report['rendered_results'] != expected_results:
            raise ValueError('GORICAL_PAGES_SCORE_RESULT_COUNT_MISMATCH')
        if owner_witness is not None:
            _require_owner_result_rendered(Path(folder), packet, owner_witness, expected_results)
        if browser_executable is not None and publication_base is None:
            from race_ai.gorical.pages_browser import verify_preview_in_browser

            report['browser_verification'] = verify_preview_in_browser(Path(folder), report, browser_executable)
        if owner_display_bundle and publication_base is None:
            from race_ai.gorical.owner_display import seal_preview
            from scripts.keirin_gorical_shadow import OWNER_PUBLIC_KEY

            try:
                bundle = seal_preview(Path(folder), report | context, (repo / OWNER_PUBLIC_KEY).read_bytes(), secret)
            except (OSError, TypeError, ValueError, KeyError):
                report['owner_display_hold'] = {'state': 'GORICAL_OWNER_DISPLAY_SEAL_HELD'}
    if display_dry_run:
        try:
            options = {}
            if publication_base is not None:
                options.update(publication_base=publication_base, book=book, cutoff_witnesses=cutoff_witnesses,
                               browser_executable=browser_executable)
                if owner_display_bundle:
                    options['owner_release'] = context, secret
            if display_reference is not None:
                previous = _restore_display_reference(repo, day, pin, secret, display_reference)
                old = {row['race_id']: row['result_top3'] for row in previous['races']}
                results = sum(row['race_id'] in old and row['result_status'] == 'VERIFIED'
                              and row['result_top3'] != old[row['race_id']] for row in packet['races'])
                if not results:
                    raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_NO_UPDATED_RESULTS')
                options['previous'] = previous
                report['display_reference'] = dict(
                    run_id=display_reference['run_id'], job_id=display_reference['job_id'],
                    snapshot_sha256=display_reference['snapshot_sha256'],
                    retained_races=len(old), verified_result_updates=results)
            report['display_dry_run'], report['display_view'] = _stage_display_dry_run(
                repo, runner_temp, packet, report['packet_sha256'],
                publication_at=datetime.now(timezone.utc), **options)
            if publication_base is not None:
                report['release_rehearsal'] = report['display_view'].pop('release_rehearsal')
                if browser_executable is not None:
                    report['browser_verification'] = report['display_view'].pop('browser_verification')
                if owner_display_bundle:
                    report['owner_display'] = report['display_view'].pop('owner_display')
        except (OSError, TypeError, ValueError, KeyError) as error:
            if not allow_display_hold:
                raise
            report['display_hold'] = dict(state='GORICAL_DISPLAY_VIEW_HELD', error_type=type(error).__name__)
    if bundle is not None:
        from race_ai.gorical.owner_display import write_bundle

        sealed, receipt = bundle
        try:
            write_bundle(runner_temp, sealed)
        except (OSError, TypeError, ValueError):
            report['owner_display_hold'] = {'state': 'GORICAL_OWNER_DISPLAY_TRANSPORT_HELD'}
        else:
            report['owner_display'] = receipt
    return report | context


def _score_refresh(repo, current, secret, code_sha, *, owner_display_day=None, owner_result_sha256=None):
    from race_ai.gorical.shadow_archive import score_preview_source

    if ((owner_display_day is None) != (owner_result_sha256 is None)
            or (owner_result_sha256 is not None and
                (type(owner_result_sha256) is not str or not re.fullmatch(r'[a-f0-9]{64}', owner_result_sha256)))):
        raise ValueError('GORICAL_PAGES_SCORE_OWNER_DISPLAY_EARLY_RESULT_REQUIRED')
    raw = os.environ['GORICAL_SCORE_PREVIEW']
    run_id = os.environ['GITHUB_RUN_ID']
    if len(raw) > 2048 or not re.fullmatch(r'[1-9][0-9]{0,16}', run_id):
        raise ValueError('GORICAL_PAGES_SCORE_OUTPUT_INVALID')
    rows = json.loads(raw)
    if type(rows) is not list or not 1 <= len(rows) <= 2 or any(
        type(row) is not dict or row.keys() != {'day', 'evaluation_sha256', 'score_commit'} for row in rows
    ):
        raise ValueError('GORICAL_PAGES_SCORE_OUTPUT_INVALID')
    days = [checked_day(row['day']).isoformat() for row in rows]
    if len(set(days)) != len(days):
        raise ValueError('GORICAL_PAGES_SCORE_DUPLICATE_DAY')
    if owner_display_day is not None and owner_display_day not in days:
        raise ValueError('GORICAL_PAGES_SCORE_OWNER_DISPLAY_DAY_MISSING')

    sources = []
    now = datetime.now(timezone.utc)
    for day, row in zip(days, rows, strict=True):
        score_pin = _read_pin(repo, row['score_commit'], current)
        revision = row['evaluation_sha256']
        source = score_preview_source(repo, score_pin, day, revision, code_commit=code_sha, run_id=run_id)
        observed = clock(source['observed_at'])
        if observed > now:
            raise ValueError('GORICAL_PAGES_SCORE_CLOCK_INVALID')
        if day == owner_display_day and (type(source['scored']) is not int or source['scored'] < 0):
            raise ValueError('GORICAL_PAGES_SCORE_OWNER_DISPLAY_NO_RESULT')
        sources.append((day, score_pin, revision, observed, source))

    # Finish checking the other preview before writing the one downloadable
    # bundle. Preserve the receipt order for both ordinary and owner refreshes.
    reports = {}
    for day, score_pin, revision, observed, source in sorted(sources, key=lambda item: item[0] == owner_display_day):
        options = {}
        if day == owner_display_day:
            options = dict(owner_display_bundle=True, expected_results=source['scored'],
                           owner_result_sha256=owner_result_sha256)
        report = _render_report(repo, day, source['official_index_commit'], secret, observed, code_sha, **options)
        if report['rendered_results'] != source['scored']:
            raise ValueError('GORICAL_PAGES_SCORE_RESULT_COUNT_MISMATCH')
        reports[day] = dict(report, score_archive_commit=score_pin, evaluation_sha256=revision)
    return dict(schema='GORICAL_SCORE_PAGES_REFRESH_V1', published=False, previews=[reports[day] for day in days])


def main(argv=None):
    from race_ai.keirin_nationwide_cipher_history import _cmd
    from race_ai.keirin_official_nationwide_records import fetch_partial_head

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day')
    parser.add_argument('--index-commit')
    parser.add_argument('--upstream-run')
    parser.add_argument('--upstream-sha')
    parser.add_argument('--browser-check', action='store_true',
                        help='Verify a manual protected preview with the runner-provided browser.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--score-refresh', action='store_true')
    mode.add_argument('--p1-refresh', action='store_true')
    parser.add_argument('--display-dry-run', action='store_true',
                        help='Read back a private display from a pinned manual preview or the attested P1 job.')
    parser.add_argument('--owner-display-bundle', action='store_true',
                        help='Seal the exact private preview on an attested, pinned, or verified result refresh.')
    parser.add_argument('--display-reference-run',
                        help='Authenticate a prior pinned manual display receipt before applying official results.')
    parser.add_argument('--publication-base',
                        help='Rehearse the first release against this exact current Pages commit without pushing.')
    args = parser.parse_args(argv)
    phase = 'PREFLIGHT'
    try:
        if args.score_refresh:
            runtime, allowed_events = SCORE_RUNTIME, ('workflow_run', 'repository_dispatch')
        elif args.p1_refresh:
            runtime, allowed_events = P1_RUNTIME, ('repository_dispatch', 'schedule')
        else:
            runtime, allowed_events = RUNTIME, ('workflow_run', 'workflow_dispatch')
        if any(os.getenv(key) != value for key, value in runtime.items()):
            raise ValueError('GORICAL_PAGES_PROTECTED_RUNTIME_REQUIRED')
        event = os.getenv('GITHUB_EVENT_NAME')
        if event not in allowed_events:
            raise ValueError('GORICAL_PAGES_EVENT_INVALID')
        render_options = {}
        owner_display_day = owner_result_sha256 = None
        pinned_manual = (event == 'workflow_dispatch' and args.day and args.index_commit
                         and not (args.upstream_run or args.upstream_sha))
        if args.owner_display_bundle:
            if args.score_refresh:
                from scripts.keirin_gorical_score import _verify_event

                if event != 'repository_dispatch':
                    raise ValueError('GORICAL_PAGES_SCORE_OWNER_DISPLAY_EARLY_RESULT_REQUIRED')
                owner_display_day = checked_day(os.environ['GORICAL_SCORE_OWNER_DISPLAY_DAY']).isoformat()
                notice = _verify_event(datetime.now(timezone.utc))
                if (notice is None or notice['day'] != owner_display_day
                        or type(notice.get('result_sha256')) is not str
                        or not re.fullmatch(r'[a-f0-9]{64}', notice['result_sha256'])):
                    raise ValueError('GORICAL_PAGES_SCORE_OWNER_DISPLAY_EARLY_RESULT_REQUIRED')
                owner_result_sha256 = notice['result_sha256']
            else:
                if not (args.p1_refresh or pinned_manual):
                    raise ValueError('GORICAL_PAGES_OWNER_DISPLAY_PINNED_MANUAL_REQUIRED')
                render_options['owner_display_bundle'] = True
        if args.display_dry_run:
            if not (args.p1_refresh or pinned_manual):
                raise ValueError('GORICAL_PAGES_DISPLAY_PINNED_MANUAL_REQUIRED')
            render_options['display_dry_run'] = True
            if args.p1_refresh:
                render_options['allow_display_hold'] = True
        if args.display_reference_run and not (args.display_dry_run and pinned_manual):
            raise ValueError('GORICAL_PAGES_DISPLAY_REFERENCE_PINNED_MANUAL_REQUIRED')
        if args.publication_base is not None:
            if (not pinned_manual or not args.display_dry_run or args.display_reference_run
                    or not re.fullmatch(r'[a-f0-9]{40}', args.publication_base)):
                raise ValueError('GORICAL_PAGES_RELEASE_PINNED_DRY_RUN_REQUIRED')
            render_options['publication_base'] = args.publication_base
        if args.browser_check:
            if event != 'workflow_dispatch' or args.score_refresh or args.p1_refresh:
                raise ValueError('GORICAL_PAGES_BROWSER_MANUAL_REQUIRED')
            executable = which('google-chrome') or which('chromium')
            if executable is None:
                raise ValueError('GORICAL_PAGES_BROWSER_UNAVAILABLE')
            render_options['browser_executable'] = executable
        if args.score_refresh and any((args.day, args.index_commit, args.upstream_run, args.upstream_sha)):
            raise ValueError('GORICAL_PAGES_SCORE_INPUT_MISMATCH')
        if args.p1_refresh:
            if not args.index_commit or any((args.day, args.upstream_run, args.upstream_sha)):
                raise ValueError('GORICAL_PAGES_P1_INPUT_MISMATCH')
            if event == 'repository_dispatch':
                require_source_ready_dispatch(os.environ, allow_supplement=True, allow_early_source=True)
        repo = Path(os.environ['GITHUB_WORKSPACE']).resolve()
        code_sha = os.environ['GITHUB_SHA']
        if not re.fullmatch('[a-f0-9]{40}', code_sha) or _cmd(repo, 'rev-parse', 'HEAD')[1] != code_sha:
            raise ValueError('GORICAL_PAGES_CODE_PIN_MISMATCH')
        secret = os.environ.pop('RACE_AI_KEIRIN_PRIVATE_RSA_PEM', '').encode()
        if not secret:
            raise ValueError('GORICAL_PAGES_OFFICIAL_KEY_REQUIRED')
        current = fetch_partial_head(repo, with_ancestry=True)
        if args.score_refresh:
            options = (dict(owner_display_day=owner_display_day, owner_result_sha256=owner_result_sha256)
                       if owner_display_day else {})
            print(json.dumps(_score_refresh(repo, current, secret, code_sha, **options), sort_keys=True, allow_nan=False))
            return 0
        pin = _read_pin(repo, args.index_commit or current, current)
        if args.p1_refresh:
            day = _notification_day(repo, pin, os.environ['GITHUB_RUN_ID'], code_sha, required_event=event)
        elif event == 'workflow_run':
            if args.day or args.index_commit or not args.upstream_run or not args.upstream_sha:
                raise ValueError('GORICAL_PAGES_NOTIFICATION_INPUT_MISMATCH')
            day = _notification_day(repo, pin, args.upstream_run, args.upstream_sha)
        else:
            if args.upstream_run or args.upstream_sha:
                raise ValueError('GORICAL_PAGES_MANUAL_INPUT_MISMATCH')
            day = args.day or datetime.now(JST).date().isoformat()
        day = checked_day(day).isoformat()
        if args.display_reference_run:
            phase = 'REFERENCE_RECEIPT'
            render_options['display_reference'] = _load_display_reference(repo, args.display_reference_run, day, code_sha)
        phase = 'RENDER'
        report = _render_report(repo, day, pin, secret, None, code_sha, **render_options)
        if args.p1_refresh and report.get('forecast_coverage'):
            _warn_forecast_gaps(report['forecast_coverage'])
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    except (OSError, SubprocessError, TypeError, ValueError, KeyError) as error:
        hold = dict(state='GORICAL_PAGES_PREVIEW_HELD', error_type=type(error).__name__)
        if args.display_reference_run or args.publication_base is not None:
            hold['phase'] = phase
            reason = str(error)
            if re.fullmatch(r'(?:GORICAL_PAGES_|GORICAL_PUBLIC_PREVIEW_|GITHUB_EVIDENCE_)[A-Z0-9_]{1,64}', reason):
                hold['reason'] = reason
        print(json.dumps(hold, sort_keys=True))
        return 2
    return 0


def _warn_forecast_gaps(coverage):
    counts = coverage['counts']
    if counts is None:
        print('::warning title=GORICAL forecast coverage::Unable to reconcile the forecast archive.',
              file=sys.stderr)
        return
    unfrozen = counts['t15_due_without_frozen_forecast']
    awaiting_origin = counts['t15_due_frozen_without_verified_origin']
    projection_holds = counts['verified_origin_held_at_projection']
    if unfrozen or awaiting_origin or projection_holds:
        print(f'::warning title=GORICAL forecast coverage::Missing at T-15: {unfrozen} forecasts, '
              f'{awaiting_origin} independent origins. Verified origins held from preview: {projection_holds}.',
              file=sys.stderr)


if __name__ == '__main__':
    raise SystemExit(main())
