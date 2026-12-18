"""Locked-down Japan-region HTTP relay for RACE-AI public Keirin pages (WINTICKET / netkeirin / OddsPark).

Designed to run on Google Cloud Run (`asia-northeast1` Tokyo free tier) or any Japan-IP host.
- Zero external dependencies (Python 3.12 stdlib only).
- Strict host allowlist: cannot be used as an open proxy.
- Shared-secret authentication via `X-Relay-Secret` header (`JP_RELAY_SECRET` env var).
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import os
import urllib.error
import urllib.parse
import urllib.request

ALLOWED_HOSTS = frozenset({
    'api.winticket.jp',
    'www.winticket.jp',
    'winticket.jp',
    'keirin.netkeiba.com',
    'www.oddspark.com',
    'keirin.kdreams.jp',
})
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
)
MAX_BYTES = 8 * 1024 * 1024


def validate_target_url(raw_url: str) -> str | None:
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return None
    if parsed.scheme != 'https':
        return None
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        return None
    if (parsed.hostname or '').lower() not in ALLOWED_HOSTS:
        return None
    return raw_url


class RelayHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        # Keep logs concise without printing secrets
        print(f'JP_RELAY {self.address_string()} {fmt % args}', flush=True)

    def _send_text(self, code: int, body: str) -> None:
        b = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path in ('/', '/healthz'):
            self._send_text(200, 'ok')
            return
        if parsed.path != '/fetch':
            self._send_text(404, 'not found')
            return

        expected_secret = (os.environ.get('JP_RELAY_SECRET') or '').strip()
        if expected_secret:
            provided = (self.headers.get('X-Relay-Secret') or '').strip()
            if not hmac.compare_digest(provided, expected_secret):
                self._send_text(401, 'unauthorized')
                return

        qs = urllib.parse.parse_qs(parsed.query)
        target = validate_target_url((qs.get('url') or [''])[0])
        if not target:
            self._send_text(400, 'disallowed target url')
            return

        accept = self.headers.get('X-Target-Accept') or 'application/json, text/html;q=0.9,*/*;q=0.8'
        referer = self.headers.get('X-Target-Referer') or 'https://www.winticket.jp/keirin/'
        req = urllib.request.Request(
            target,
            headers={
                'User-Agent': USER_AGENT,
                'Accept': accept,
                'Accept-Language': 'ja,en-US;q=0.8,en;q=0.7',
                'Referer': referer,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                data = resp.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    self._send_text(502, 'upstream response too large')
                    return
                ctype = resp.headers.get('Content-Type') or 'application/octet-stream'
                self.send_response(int(resp.status))
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as exc:
            self._send_text(int(exc.code), f'upstream http {exc.code}')
        except Exception as exc:
            self._send_text(502, f'upstream error: {type(exc).__name__}')


def main() -> None:
    port = int(os.environ.get('PORT', '8080'))
    server = ThreadingHTTPServer(('0.0.0.0', port), RelayHandler)
    print(f'JP_RELAY listening on :{port}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
