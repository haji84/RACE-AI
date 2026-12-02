from hashlib import sha256
from http.client import HTTPConnection
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
from shutil import which
from tempfile import TemporaryDirectory
import unittest

from race_ai.gorical.pages_browser import _preview_server, verify_preview_in_browser


ROOT = Path(__file__).resolve().parents[1]
MAC_CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
CHROME = which('google-chrome') or which('chromium') or (str(MAC_CHROME) if MAC_CHROME.is_file() else '')
try:
    PLAYWRIGHT = version('playwright')
except PackageNotFoundError:
    PLAYWRIGHT = None


class PreviewBrowserTest(unittest.TestCase):
    def test_invalid_staging_proof_fails_before_opening_browser(self):
        with TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, '^GORICAL_PAGES_BROWSER_INPUT_HELD$'):
                verify_preview_in_browser(Path(folder), {'html_sha256': 'private-resource'}, '/dev/null')

    def test_loopback_server_only_serves_exact_enabled_paths(self):
        with _preview_server({'/style.css': b'body { }'}) as origin:
            connection = HTTPConnection(origin.removeprefix('http://'), timeout=1)
            try:
                for path, expected in (('/style.css', 200), ('/style.css?extra', 404), ('/private-key', 404),
                                       ('/..%2fstyle.css', 404)):
                    connection.request('GET', path)
                    response = connection.getresponse()
                    self.assertEqual(response.status, expected)
                    self.assertEqual(response.read(), b'body { }' if expected == 200 else b'')
            finally:
                connection.close()

    @unittest.skipUnless(CHROME and PLAYWRIGHT == '1.56.0', 'installed Chrome and pinned Playwright required')
    def test_actual_chrome_checks_real_preview_desktop_mobile_and_empty(self):
        from scripts.keirin_gorical_pages_preview import stage_preview
        from tests.test_gorical_pages_preview import DAY, odds, packet
        from research.chatgpt_dt_r1.policy import clock

        populated = packet()
        populated['races'].extend([
            dict(populated['races'][0], race_id='202612022802', cutoff_at=clock(DAY + 'T10:19:00+09:00').isoformat(),
                 result_status='VERIFIED', result_top3=[1, 2, 3]),
            dict(populated['races'][0], race_id='202612022701'),
        ])
        populated['races'].sort(key=lambda row: (row['cutoff_at'], row['race_id']))
        for input_packet, venues in ((populated, 2), (dict(populated, races=[]), 0)):
            with self.subTest(venues=venues), TemporaryDirectory() as folder:
                root = Path(folder)
                counts = stage_preview(ROOT, root, input_packet, odds())
                result = verify_preview_in_browser(root, counts, CHROME)
                self.assertEqual(result['schema'], 'GORICAL_PAGES_BROWSER_VERIFICATION_V1')
                self.assertEqual(result['html_sha256'], counts['html_sha256'])
                for size, width, height, columns in (('desktop', 1440, 900, 2), ('mobile', 390, 844, 1)):
                    status = result['viewports'][size]
                    self.assertEqual((status['viewport_width'], status['viewport_height']), (width, height))
                    for key in ('rendered_races', 'rendered_results', 'rendered_quotes'):
                        self.assertEqual(status[key], counts[key])
                    self.assertEqual(status['loaded_stylesheets'], 2)
                    self.assertEqual(status['race_grid_columns'], columns if venues else None)
                    self.assertEqual(status['venue_links_checked'], venues)
                    self.assertEqual(status['empty_state_verified'], not venues)
                    self.assertTrue(status['no_horizontal_overflow'])
                if venues:
                    self.assertEqual(counts['rendered_results'], 1)
                    self.assertEqual(counts['rendered_quotes'], 1)
                    index = root / 'gorical' / 'index.html'
                    with _preview_server({'/style.css': b'body { min-width: 9999px !important; }'}) as other:
                        document = re.sub(r'  <meta http-equiv="Content-Security-Policy"[^>]*>\n', '',
                                          index.read_text(encoding='utf-8'))
                        document = document.replace('</head>', f'<link rel="stylesheet" href="{other}/style.css">\n</head>')
                        index.write_text(document, encoding='utf-8')
                        counts['html_sha256'] = sha256(index.read_bytes()).hexdigest()
                        verify_preview_in_browser(root, counts, CHROME)
                    with (root / 'gorical' / 'gorical.css').open('a') as file:
                        file.write('\n.gp-races { grid-template-columns: repeat(3, 1fr) !important; }\n')
                    with self.assertRaisesRegex(ValueError, '^GORICAL_PAGES_BROWSER_LAYOUT_HELD$'):
                        verify_preview_in_browser(root, counts, CHROME)
