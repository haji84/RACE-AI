from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from research.chatgpt_dt_r1.policy import clock
from scripts import keirin_gorical_pages_preview as pages, keirin_publish_live_odds as odds_publisher

ROOT = Path(__file__).resolve().parents[1]
DAY = '2026-12-02'
RACE = '202612022801'
CUTOFF = DAY + 'T10:30:00+09:00'
OBSERVED = DAY + 'T10:20:00+09:00'


def packet():
    return dict(schema='RACE_AI_KEIRIN_PUBLIC_GORICAL_V1', day=DAY,
                observed_at=clock(OBSERVED).isoformat(), archive_commit='a' * 40, official_originals=3, holds={},
                races=[dict(race_id=RACE, cutoff_at=clock(CUTOFF).isoformat(),
                            verified_at=clock(DAY + 'T10:00:00+09:00').isoformat(),
                            model_version='gorical-motion-v3', starter_cars=[1, 2, 3],
                            trifecta=['1-2-3', '1-3-2', '2-1-3', '2-3-1'], exacta=['1-2', '1-3'],
                            result_status='PENDING', result_top3=None)])


def odds():
    return dict(schema='KEIRIN_PUBLIC_LIVE_ODDS_V1', day=DAY, published_at=OBSERVED,
                races=[dict(race_id=RACE, cutoff_at=CUTOFF, starter_cars=[1, 2, 3],
                            markets={'3t': dict(source_url='https://keirin.kdreams.jp/tachikawa/racedetail/'
                                                '2820261202010001/', source_at=DAY + 'T10:17:00+09:00',
                                                observed_at=DAY + 'T10:18:00+09:00', state='open',
                                                quotes={'1-2-3': 21.5, '3-2-1': 76.1},
                                                checked_tickets=['1-2-3', '3-2-1'])})])


class GoricalPagesPreviewTests(unittest.TestCase):
    def test_score_refresh_rejects_manual_or_untrusted_invocation_before_key(self):
        for env, args in (
            (dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='workflow_dispatch'), ['--score-refresh']),
            (dict(pages.RUNTIME, GITHUB_EVENT_NAME='workflow_run'), ['--score-refresh']),
            (dict(pages.SCORE_RUNTIME, GITHUB_EVENT_NAME='workflow_run'), ['--score-refresh', '--day', DAY]),
        ):
            with self.subTest(env=env, args=args), patch.dict(os.environ, dict(
                env, RACE_AI_KEIRIN_PRIVATE_RSA_PEM='fixture-only'), clear=True), redirect_stdout(StringIO()) as out:
                self.assertEqual(pages.main(args), 2)
                self.assertEqual(os.environ['RACE_AI_KEIRIN_PRIVATE_RSA_PEM'], 'fixture-only')
                self.assertEqual(json.loads(out.getvalue())['state'], 'GORICAL_PAGES_PREVIEW_HELD')

    def test_verified_score_refresh_reuses_the_exact_official_pin_and_observation(self):
        score_pin, official_pin, code, revision = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 64
        row = dict(day=DAY, score_commit=score_pin, evaluation_sha256=revision)
        at = clock(DAY + 'T10:47:00+09:00')
        score_source = dict(official_index_commit=official_pin, observed_at=at.isoformat(), scored=1)
        rendered = dict(rendered_results=1, published=False)
        with (patch.dict(os.environ, {'GORICAL_SCORE_PREVIEW': json.dumps([row]), 'GITHUB_RUN_ID': '1234'}),
              patch.object(pages, 'datetime', Mock(now=lambda _: datetime(2026, 12, 2, 4, tzinfo=timezone.utc))),
              patch.object(pages, '_read_pin', return_value=score_pin),
              patch('race_ai.gorical.shadow_archive.score_preview_source', return_value=score_source) as source,
              patch.object(pages, '_render_report', return_value=rendered) as render):
            result = pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            self.assertEqual(result, dict(schema='GORICAL_SCORE_PAGES_REFRESH_V1', published=False, previews=[
                dict(rendered, score_archive_commit=score_pin, evaluation_sha256=revision)]))
            source.assert_called_once_with(ROOT, score_pin, DAY, revision, code_commit=code, run_id='1234')
            render.assert_called_once_with(ROOT, DAY, official_pin, b'fixture-only', at, code)
            render.return_value = dict(rendered, rendered_results=0)
            with self.assertRaisesRegex(ValueError, 'RESULT_COUNT_MISMATCH'):
                pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            source.return_value = dict(score_source, scored=0)
            corrected = pages._score_refresh(ROOT, 'e' * 40, b'fixture-only', code)
            self.assertEqual(corrected['previews'][0]['rendered_results'], 0)

    def test_render_uses_known_race_and_only_the_published_candidates(self):
        html, counters = pages.render_preview(packet(), odds())
        self.assertIn('立川', html)
        self.assertIn('公開前プレビュー', html)
        self.assertIn('結果待ち', html)
        self.assertIn('21.5倍', html)
        self.assertNotIn('76.1倍', html)
        self.assertEqual(counters, {'rendered_races': 1, 'rendered_quotes': 1, 'rendered_results': 0})

    def test_open_quote_holds_on_stale_source_roster_or_cutoff_change(self):
        for change in (
            {'starter_cars': [1, 2, 4], 'markets': {}},
            {'cutoff_at': DAY + 'T10:32:00+09:00'},
            {'markets': {'3t': dict(odds()['races'][0]['markets']['3t'], source_at=DAY + 'T10:09:00+09:00')}},
        ):
            body = odds()
            body['races'][0].update(change)
            if not body['races'][0]['markets']:
                template = odds()['races'][0]['markets']['3t']
                body['races'][0]['markets']['3t'] = dict(template, quotes={'1-2-4': 11.2}, checked_tickets=['1-2-4'])
            with self.subTest(change=list(change)):
                self.assertEqual(pages.render_preview(packet(), body)[1]['rendered_quotes'], 0)

    def test_after_cutoff_render_shows_result_and_does_not_reuse_open_quote(self):
        page = deepcopy(packet())
        page['observed_at'] = clock(DAY + 'T10:47:00+09:00').isoformat()
        page['races'][0].update(result_status='VERIFIED', result_top3=[1, 2, 3])
        html, counters = pages.render_preview(page, odds())
        self.assertIn('締切済み', html)
        self.assertIn('公式結果', html)
        self.assertIn('1–2–3', html)
        self.assertNotIn('21.5倍', html)
        self.assertEqual(counters, {'rendered_races': 1, 'rendered_quotes': 0, 'rendered_results': 1})

    def test_existing_odds_refresh_only_accepts_matching_gorical_targets(self):
        target = odds_publisher.Target(CUTOFF, [1, 2, 3], {'3t': {'3-2-1'}, '2t': set()})
        store = Mock()
        store.read_previous.return_value = json.dumps(packet()).encode()
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: target})
        self.assertEqual(target.wanted['3t'], {'3-2-1', *packet()['races'][0]['trifecta']})
        self.assertEqual(target.wanted['2t'], set(packet()['races'][0]['exacta']))
        store.read_previous.assert_called_once_with('b' * 40, f'gorical/{DAY}.json')
        different = odds_publisher.Target(DAY + 'T10:32:00+09:00', [1, 2, 3], {'3t': {'3-2-1'}, '2t': set()})
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: different})
        self.assertEqual(different.wanted, {'3t': {'3-2-1'}, '2t': set()})
        store.read_previous.return_value = b'{"bad": true}'
        odds_publisher._add_gorical_targets(store, 'b' * 40, DAY, {RACE: target})
        self.assertEqual(target.wanted['2t'], set(packet()['races'][0]['exacta']))

    def test_staging_groups_interleaved_cutoffs_without_losing_rows(self):
        page = packet()
        first = page['races'][0]
        page['races'] += [dict(first, race_id='202612023401', cutoff_at=clock(DAY + 'T10:31:00+09:00').isoformat()),
                          dict(first, race_id='202612022802', cutoff_at=clock(DAY + 'T10:32:00+09:00').isoformat())]
        with TemporaryDirectory() as folder:
            result = pages.stage_preview(ROOT, Path(folder), page, None)
        self.assertEqual(result['rendered_races'], 3)

    def test_staging_produces_only_the_three_site_files(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            report = pages.stage_preview(ROOT, out, packet(), None)
            self.assertEqual(report['rendered_races'], 1)
            self.assertEqual(report['rendered_quotes'], 0)
            self.assertEqual(sorted(str(file.relative_to(out)) for file in out.rglob('*') if file.is_file()),
                             ['gorical/gorical.css', 'gorical/index.html', 'style.css'])
            self.assertFalse((out / 'gorical' / 'forecast.json').exists())
            with self.assertRaises(ValueError):
                pages.stage_preview(ROOT, out, packet(), None)
