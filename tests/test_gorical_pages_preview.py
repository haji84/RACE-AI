from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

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
