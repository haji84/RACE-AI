"""Render the ephemeral GORICAL Pages staging content in stock Chrome."""

from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
import os
from pathlib import Path
import re
from threading import Thread

from research.chatgpt_dt_r1.policy import digest


SCHEMA = 'GORICAL_PAGES_BROWSER_VERIFICATION_V1'
_PAGE = '/gorical/index.html'
_ASSETS = {_PAGE: 'text/html; charset=utf-8', '/style.css': 'text/css', '/gorical/gorical.css': 'text/css'}
_SELECTORS = {'rendered_races': 'article.gp-race', 'rendered_results': '.gp-result[data-result-state="VERIFIED"]',
              'rendered_quotes': '.gp-price'}
_VIEWPORTS = {'desktop': (1440, 900, 2), 'mobile': (390, 844, 1)}
_INPUT_HELD = 'GORICAL_PAGES_BROWSER_INPUT_HELD'
_LAYOUT_HELD = 'GORICAL_PAGES_BROWSER_LAYOUT_HELD'
_RUNTIME_HELD = 'GORICAL_PAGES_BROWSER_RUNTIME_HELD'


@contextmanager
def _preview_server(files):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in files:
                self.send_response(404)
                self.end_headers()
                return
            body = files[self.path]
            self.send_response(200)
            self.send_header('Content-Type', _ASSETS[self.path])
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    class Server(ThreadingHTTPServer):
        def handle_error(self, _request, _client_address):
            return

    with Server(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            worker.join()


def _check_page(page, origin, expected, width, height, columns):
    response = page.goto(origin + _PAGE, wait_until='load')
    if response is None or not response.ok:
        raise ValueError(_LAYOUT_HELD)
    counts = {key: page.locator(selector + ':visible').count() for key, selector in _SELECTORS.items()}
    if counts != expected or any(page.locator(selector).count() != expected[key] for key, selector in _SELECTORS.items()):
        raise ValueError(_LAYOUT_HELD)
    layout = page.evaluate('''([width, height, sheets, columns]) => {
      const doc = document.documentElement;
      const styles = Array.from(document.querySelectorAll('link[rel="stylesheet"]'));
      const loaded = sheets.filter(path => styles.some(link =>
        link.href === location.origin + path && link.sheet?.cssRules.length)).length;
      const visible = window.innerWidth === width && window.innerHeight === height &&
        doc.clientWidth <= width && doc.scrollWidth <= doc.clientWidth &&
        document.body.scrollWidth <= doc.clientWidth;
      const grids = Array.from(document.querySelectorAll('.gp-races'));
      const correctGrid = grids.every(grid => {
        const css = getComputedStyle(grid);
        return grid.querySelector('.gp-race') && css.display === 'grid' &&
          css.gridTemplateColumns.trim().split(/\\s+/).length === columns;
      });
      const venues = Array.from(document.querySelectorAll('section.gp-venue'));
      const links = Array.from(document.querySelectorAll('.gp-venues a'));
      const targets = new Set(links.map(link => link.getAttribute('href')));
      const validLinks = grids.length === venues.length && links.length === venues.length &&
        targets.size === venues.length && venues.every(venue => {
          const id = venue.getAttribute('aria-labelledby');
          return /^venue-[0-9]{2}$/.test(id) && targets.has('#' + id) &&
            document.querySelectorAll('#' + id).length === 1 &&
            venue.contains(document.getElementById(id)) && venue.querySelector('.gp-races');
        });
      return {loaded, visible, correctGrid, validLinks, venues: venues.length};
    }''', [width, height, [path for path in _ASSETS if path != _PAGE], columns])
    empty = expected['rendered_races'] == 0
    if (layout['loaded'] != 2 or not layout['visible'] or not layout['correctGrid'] or not layout['validLinks']
            or bool(layout['venues']) == empty or page.locator('.gp-empty:visible').count() != int(empty)):
        raise ValueError(_LAYOUT_HELD)
    if empty and not page.locator('.gp-empty').inner_text().strip():
        raise ValueError(_LAYOUT_HELD)
    links = page.locator('.gp-venues a')
    for index in range(layout['venues']):
        link = links.nth(index)
        anchor = link.get_attribute('href')
        link.click()
        if not page.evaluate('''anchor => location.hash === anchor &&
                document.querySelector(':target')?.id === anchor.slice(1)''', anchor):
            raise ValueError(_LAYOUT_HELD)
    return dict(counts, viewport_width=width, viewport_height=height,
                loaded_stylesheets=layout['loaded'], race_grid_columns=None if empty else columns,
                no_horizontal_overflow=True, venue_links_checked=layout['venues'], empty_state_verified=empty)


def verify_preview_in_browser(root, expected_counts, executable):
    """Check both layouts against the exact staged HTML and return aggregate proof."""
    try:
        expected = {key: expected_counts[key] for key in _SELECTORS}
        if (any(type(value) is not int or value < 0 for value in expected.values())
                or not Path(executable).is_file() or not os.access(executable, os.X_OK)):
            raise ValueError(_INPUT_HELD)
        root = Path(root)
        paths = {path: root / path.lstrip('/') for path in _ASSETS}
        if (root.is_symlink() or (root / 'gorical').is_symlink()
                or any(path.is_symlink() or not path.is_file() for path in paths.values())):
            raise ValueError(_INPUT_HELD)
        files = {path: source.read_bytes() for path, source in paths.items()}
        html_sha = sha256(files[_PAGE]).hexdigest()
        if html_sha != expected_counts['html_sha256']:
            raise ValueError(_INPUT_HELD)
    except (KeyError, OSError, TypeError, ValueError):
        raise ValueError(_INPUT_HELD) from None

    try:
        if version('playwright') != '1.56.0':
            raise ValueError(_RUNTIME_HELD)
        from playwright.sync_api import Error, sync_playwright
    except (ImportError, ValueError):
        raise ValueError(_RUNTIME_HELD) from None
    try:
        with _preview_server(files) as origin, sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=str(executable), timeout=15_000,
                                             env={'PATH': os.defpath, 'LANG': 'C.UTF-8'})
            try:
                chrome = browser.version
                if not re.fullmatch(r'[0-9]+(?:\.[0-9]+){3}', chrome):
                    raise ValueError(_RUNTIME_HELD)
                views = {}
                for name, (width, height, columns) in _VIEWPORTS.items():
                    context = browser.new_context(viewport={'width': width, 'height': height},
                                                  is_mobile=name == 'mobile', java_script_enabled=False,
                                                  service_workers='block', accept_downloads=False)
                    try:
                        allowed = {origin + path for path in _ASSETS}
                        context.route('**/*', lambda route: route.continue_() if route.request.url in allowed
                                      else route.abort())
                        page = context.new_page()
                        page.set_default_timeout(4_000)
                        views[name] = _check_page(page, origin, expected, width, height, columns)
                    finally:
                        context.close()
            finally:
                browser.close()
    except (Error, OSError):
        raise ValueError(_RUNTIME_HELD) from None
    report = dict(schema=SCHEMA, html_sha256=html_sha, chrome_version=chrome, viewports=views)
    return dict(report, evidence_sha256=digest(report))
