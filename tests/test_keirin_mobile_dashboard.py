"""Tests for 100%-Japanese mobile dashboard JSON builder, sanitizer, and HTML/CSS assets."""
import json
from pathlib import Path
import re
import tempfile
import unittest

from race_ai import keirin_mobile_dashboard as dash

REPO_ROOT = Path(__file__).resolve().parent.parent
MOBILE_DIR = REPO_ROOT / 'web' / 'keirin_mobile'


class MobileDashboardTests(unittest.TestCase):
    def test_format_line_prediction_formats_japanese_keirin_notation(self):
        self.assertEqual(dash.format_line_prediction([[1, 5, 2], [4, 3], [7, 6]]), '← 1 5 2 ・ 4 3 ・ 7 6')
        self.assertEqual(dash.format_line_prediction(None), '並び未確定')
        self.assertEqual(dash.format_line_prediction([[1, 2]], contested=True), '競り・並び不確定')

    def test_sample_dashboard_payload_is_strictly_japanese_and_complete(self):
        payload = dash.build_sample_dashboard_payload()

        self.assertEqual(payload['app_title'], '競輪AI 勝負レース速報')
        self.assertGreater(payload['counts']['priority'], 0)
        self.assertEqual(payload['counts']['total'], len(payload['all_races']))
        self.assertTrue(all(r['is_priority'] and r['rank'] in ('SS', 'S', 'A') for r in payload['priority_races']))

        # Analytics cover today, cumulative, SS/S-D ranks, play styles, and daily history
        analytics = payload['analytics']
        self.assertEqual([r['rank'] for r in analytics['by_rank']], ['SS', 'S', 'A', 'B', 'C', 'D'])
        self.assertGreaterEqual(len(analytics['by_style']), 2)
        self.assertGreater(analytics['today']['settled_races'], 0)
        self.assertGreater(analytics['cumulative']['settled_races'], analytics['today']['settled_races'])

        # Round-trip write & strict cleanliness check (no English model IDs or 64-hex hashes)
        with tempfile.TemporaryDirectory() as tmp:
            out = dash.write_dashboard_json(payload, Path(tmp) / 'latest.json')
            raw = out.read_text(encoding='utf-8')
            self.assertNotRegex(raw, r'\b[0-9a-fA-F]{64}\b')
            self.assertNotIn('keirin-conditional-order', raw)
            self.assertNotIn('keirin-stacking', raw)
            self.assertNotIn('chatgpt-dt-r1', raw)
            self.assertNotIn('multisport-', raw)

    def test_sanitizer_rejects_leaked_model_id_or_sha256_in_display_text(self):
        payload = dash.build_sample_dashboard_payload()
        payload['all_races'][0]['reason_ja'] = 'keirin-stacking-ensemble-v1 の出力です'
        with self.assertRaises(ValueError):
            dash._assert_clean_text(payload, 'test_model_id')

        payload2 = dash.build_sample_dashboard_payload()
        payload2['all_races'][0]['reason_ja'] = '検証ハッシュ ' + ('a' * 64)
        with self.assertRaises(ValueError):
            dash._assert_clean_text(payload2, 'test_hash')

    def test_static_mobile_assets_exist_and_expose_no_forbidden_english_ids(self):
        index_html = (MOBILE_DIR / 'index.html').read_text(encoding='utf-8')
        style_css = (MOBILE_DIR / 'style.css').read_text(encoding='utf-8')
        app_js = (MOBILE_DIR / 'app.js').read_text(encoding='utf-8')
        latest_json = json.loads((MOBILE_DIR / 'data' / 'latest.json').read_text(encoding='utf-8'))

        # Verify 3 tabs in Japanese
        for label in ('本日の勝負レース', '全レース・結果照合', '収支・成績分析'):
            self.assertIn(label, index_html)
        # Verify zero horizontal scroll rules in CSS
        self.assertIn('overflow-x: hidden', style_css)
        self.assertIn('max-width: 480px', style_css)
        # Verify HTML has no forbidden English model IDs or SHA hashes
        self.assertNotRegex(index_html, r'\b[0-9a-fA-F]{64}\b')
        for forbidden in ('keirin-conditional-order', 'chatgpt-dt-r1', 'keirin-stacking-ensemble', 'SOLID_SUJI'):
            self.assertNotIn(forbidden, index_html)
        # Verify latest.json passes sanitizer and matches app.js expected fields
        dash._assert_clean_text(latest_json, 'latest_json')
        self.assertIn('priority_races', latest_json)
        self.assertIn('all_races', latest_json)
        self.assertIn('analytics', latest_json)
        self.assertIn('./data/latest.json', app_js)


if __name__ == '__main__':
    unittest.main()
