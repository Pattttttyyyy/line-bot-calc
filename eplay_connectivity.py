"""Temporary, cached connectivity report for two fixed public supplier roots.

No caller URLs, cookies, bank/card data, credentials, inventory or LINE APIs.
"""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.request import build_opener, HTTPRedirectHandler, Request
from urllib.error import HTTPError

_LOCK = threading.Lock()
_CACHE = None
_EXPIRES = 0
ROOTS = ('https://e-play.tw/', 'https://emms.free-card.com.tw/')
# Public-root controls diagnose virtual-host differences without receipt data.
HOST_CONTROLS = ('https://e-Play.tw/', 'https://e-play.tw:443/', 'https://emms.free-card.com.tw:443/')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _classify(data, headers):
    text = data.decode('utf-8', 'replace').lower()
    signatures = [name for name, marker in (
        ('cloudflare', 'cloudflare'), ('captcha', 'captcha'),
        ('javascript_challenge', 'enable javascript'), ('access_denied', 'access denied'),
        ('nginx', 'nginx'), ('iis', 'internet information services'),
        ('service_unavailable', 'service unavailable'), ('envoy', 'envoy')) if marker in text]
    return dict(signatures=signatures, retry_after_numeric=str(headers.get('Retry-After', '')).isdigit(),
                server_class=next((name for name in ('cloudflare','nginx','envoy','iis','apache')
                                  if name in headers.get('Server','').lower()), 'other'))


def _read(pair):
    root, client = pair
    try:
        if client == 'urllib':
            try:
                response = build_opener(_NoRedirect()).open(Request(root,
                    headers={'User-Agent': 'StockReceiptReader/1.0'}), timeout=8)
            except HTTPError as error:
                response = error
            with response:
                status, headers, body = response.code, response.headers, response.read(16384)
        else:
            import requests
            with requests.get(root, headers={'User-Agent': 'StockReceiptReader/1.0'},
                              timeout=8, allow_redirects=False, stream=True) as response:
                status, headers, body = response.status_code, response.headers, response.raw.read(16384)
        return dict(host=root.split('/')[2], client=client, status=status, **_classify(body, headers))
    except Exception as error:
        # Never expose exception text; it can include network configuration.
        return dict(host=root.split('/')[2], client=client, error=type(error).__name__)


def report():
    global _CACHE, _EXPIRES
    if _CACHE is not None and time.monotonic() < _EXPIRES:
        return _CACHE
    if not _LOCK.acquire(blocking=False):
        return {'state':'busy'}
    try:
        if _CACHE is not None and time.monotonic() < _EXPIRES:
            return _CACHE
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(_read,[(root,client) for root in ROOTS for client in ('urllib','requests')]+[(root,'urllib') for root in HOST_CONTROLS]))
        _CACHE={'state':'complete','results':results,
                'proxy_configured':any(key in os.environ for key in ('HTTPS_PROXY','HTTP_PROXY','ALL_PROXY','https_proxy','http_proxy','all_proxy'))}
        _EXPIRES=time.monotonic()+3600
        return _CACHE
    finally:
        _LOCK.release()
