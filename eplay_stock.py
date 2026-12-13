"""Read-only e-PLAY receipts for explicit stock commands; never redeem cards."""
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit, parse_qs, urljoin
from urllib.request import build_opener, HTTPRedirectHandler, Request

MAX_BYTES = 2 * 1024 * 1024


def validate_url(url):
    try:
        p = urlsplit(url)
        valid = (p.scheme == 'https' and p.port in (None, 443) and
                 not p.username and not p.password and not p.fragment)
        host = (p.hostname or '').lower()
        path_ok = ((host == 'e-play.tw' and re.fullmatch(r'/[A-Za-z0-9]{7}', p.path)) or
                   (host == 'emms.free-card.com.tw' and re.fullmatch(r'/o/[A-Fa-f0-9]{32}', p.path)))
        q = parse_qs(p.query, strict_parsing=True)
        if not valid or not path_ok or set(q) != {'c'} or len(q['c']) != 1 or not re.fullmatch(r'\d{14}', q['c'][0]):
            raise ValueError()
    except (ValueError, KeyError):
        raise ValueError('僅接受完整的 e-PLAY 商品購買明細連結。') from None
    return url


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_receipt(url, deadline):
    from urllib.error import HTTPError
    opener = build_opener(_NoRedirect())
    for _ in range(4):
        validate_url(url)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('讀取 e-PLAY 逾時，請稍後重試；本次未入庫。')
        try:
            response = opener.open(Request(url, headers={'User-Agent': 'StockReceiptReader/1.0'}), timeout=min(8, remaining))
        except HTTPError as error:
            if error.code in (301, 302, 303, 307, 308):
                location = error.headers.get('Location', '')
                error.close()
                url = urljoin(url, location)
                continue
            error.close()
            raise ValueError('無法讀取 e-PLAY 明細，請確認連結仍有效。') from None
        except Exception:
            raise ValueError('讀取 e-PLAY 失敗，請稍後重試；本次未入庫。') from None
        with response:
            if 'text/html' not in response.headers.get('Content-Type', '').lower():
                raise ValueError('e-PLAY 回傳內容不是商品明細網頁。')
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('e-PLAY 明細過大，請改貼卡號密碼。')
        try:
            return data.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('e-PLAY 明細文字編碼無法讀取。') from None
    raise ValueError('e-PLAY 連結轉址過多，請改貼卡號密碼。')


class _Rows(HTMLParser):
    def __init__(self):
        super().__init__(); self.rows = []; self.row = []; self.cell = None; self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'): self.skip += 1
        if tag == 'tr': self.row = []
        if tag in ('td', 'th'): self.cell = []

    def handle_data(self, data):
        if self.cell is not None and not self.skip: self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.skip: self.skip -= 1
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(self.cell).strip()); self.cell = None
        if tag == 'tr' and self.row: self.rows.append(self.row); self.row = []


def parse_receipt(html):
    parser = _Rows(); parser.feed(html)
    products = []; cards = {}; passwords = {}; price = []; total = []
    for row in parser.rows:
        if len(row) != 2: continue
        label, value = row
        if label == '商品名稱':
            m = re.fullmatch(r'MyCard\s*(1000|3000|5000|10000)點(?:\([^\n]*\))?', value, re.I)
            if not m: raise ValueError('目前連結入庫僅支援 MyCard 1000／3000／5000／10000 點。')
            products.append('MY1萬' if m[1] == '10000' else 'MY' + m[1])
        if label in ('商品單價', '交易總金額'):
            if not re.fullmatch(r'\d{1,3}(?:,\d{3})*(?:\.0{1,2})?|\d+(?:\.0{1,2})?', value):
                raise ValueError('e-PLAY 明細金額格式不完整，未入庫。')
            (price if label == '商品單價' else total).append(int(value.replace(',', '').split('.')[0]))
        m = re.fullmatch(r'(卡號|密碼)\s*(\d+)', label)
        if m:
            dest = cards if m[1] == '卡號' else passwords
            index = int(m[2]); value = value.strip()
            if index in dest or not re.fullmatch(r'[A-Z0-9]{12}', value):
                raise ValueError('e-PLAY 卡號或密碼格式不完整，未入庫。')
            dest[index] = value
    if len(products) != 1 or not cards or set(cards) != set(passwords) or sorted(cards) != list(range(1, len(cards)+1)):
        raise ValueError('e-PLAY 商品或卡號密碼不完整，未入庫。')
    if len(price) != 1 or len(total) != 1 or price[0] <= 0 or price[0]*len(cards) != total[0]:
        raise ValueError('e-PLAY 明細張數與總金額不符，未入庫。')
    serials = [cards[i]+' '+passwords[i] for i in sorted(cards)]
    if len(set(cards.values())) != len(cards):
        raise ValueError('e-PLAY 明細有重複卡號，未入庫。')
    return dict(product=products[0], serials=serials, total=len(serials), segment=None)


def parse_stock_in(raw_lines, product_text, resolve_alias):
    text = '\n'.join(raw_lines)
    urls = re.findall(r'https?://[^\s<>]+', text)
    if not urls: return None
    if len(urls) > 3 or len(set(urls)) != len(urls):
        raise ValueError('每次最多貼 3 個不同的 e-PLAY 明細連結。')
    for url in urls: validate_url(url)
    # Titles supplied with the purchase SMS are optional; do not mix cards or
    # unknown text with links and silently discard them.
    remainder = text
    for url in urls: remainder = remainder.replace(url, '')
    remainder = remainder.splitlines()
    head = remainder[0].removeprefix('入庫').strip()
    if any(line.strip() not in ('', '[e-PLAY]您的商品購買明細') for line in remainder[1:]):
        raise ValueError('連結入庫請只貼購買明細連結，勿混入其他卡號或文字。')
    if head and head != product_text:
        raise ValueError('請將 e-PLAY 連結放在 /入庫 的下一行。')
    product = resolve_alias(head) if head else None
    deadline = time.monotonic() + 24
    batches = [parse_receipt(fetch_receipt(url, deadline)) for url in urls]
    if product and any(b['product'] != product for b in batches):
        raise ValueError('連結內的商品與指定商品不符；混合面額請只寫 /入庫，不指定商品。')
    serials = [s for batch in batches for s in batch['serials']]
    if len({s.split()[0] for s in serials}) != len(serials):
        raise ValueError('多個 e-PLAY 明細包含重複卡號，未入庫。')
    grouped = {}
    for batch in batches:
        grouped.setdefault(batch['product'], []).extend(batch['serials'])
    groups = [dict(product=code, serials=values) for code, values in sorted(grouped.items())]
    return dict(product=batches[0]['product'], serials=serials, total=len(serials), segment=None, batches=groups)


def import_batches(event, ns, batches, note):
    """Commit all products together, then mirror each committed batch to Sheets."""
    conn = ns['get_db']()
    results = []
    try:
        for batch in batches:
            result = ns['stock_in_serials'](ns['get_operator'](event), ns['get_context_id'](event),
                batch['product'], batch['serials'], note=note, transaction=conn)
            if not result['ok']:
                raise ValueError('找不到商品：' + batch['product'] + '；本次全部未入庫。')
            results.append(result)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    lines = ['✅ e-PLAY 入庫完成']
    for result in results:
        code = result['product']['code']
        lines += [f"{code}：新增 {len(result['added'])} 張／重複 {len(result['duplicates'])} 張",
                  f"批次：{result['batch_no']}｜目前庫存：{result['stock']} 張"]
        try:
            synced = ns['append_product_stock_in'](code, result['added'], batch_no=result['batch_no'], note=note)
        except Exception:
            synced = False
        if not synced:
            lines.append(f'⚠️ {code} 商品分頁尚未同步完整；資料庫已入庫，勿重複操作。')
    if note: lines.append('備註：' + note)
    if len(results) > 1: lines.append('各面額分批記錄；如需撤回，請逐批操作。')
    ns['reply'](event, '\n'.join(lines))
