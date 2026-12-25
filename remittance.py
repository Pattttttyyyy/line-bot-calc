"""Receipt OCR and explicit, administrator-only bank reconciliation.

Images are never evidence of settlement. Pending metadata uses zero-amount
events; only a separate administrator command can credit the locked account.
No image bytes, full account numbers or raw OCR text are persisted.
"""
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
import unicodedata
from datetime import datetime
from decimal import Decimal

from group_credit import CreditError, GroupCredit, can_buy, group_context, money, validate_identity, ledger_only

CUSTOMERS = ('軒', '小余')
KINDS = ('remittance_pending', 'remittance_confirmed', 'remittance_void')
OCR_LOCK = threading.Lock()
SHEET_LOCK = threading.RLock()
MAX_BYTES = 8 * 1024 * 1024
COMMANDS = ('/匯款查詢', '/匯款入帳', '/匯款作廢')


def duplicate_hint_conditions(current, previous):
    """Only comparable bank-transfer fields count; ledger creation time is not one."""
    matches=[]
    for key,label,pattern in (
        ('when','匯款時間',r'\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}'),
        ('payer_tail','付款末四碼',r'\d{4}'),
    ):
        value=current.get(key)
        if isinstance(value,str) and re.fullmatch(pattern,value) and value==previous.get(key):
            matches.append(label)
    return matches


def detail_receipt(t):
    """Read one expanded incoming item or a strongly structured postal slip.

    Balances and collapsed list items are never transfer amounts. These are
    pending metadata only; account familiarity is not evidence of settlement.
    """
    number = r'[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?'
    stamp = r'(\d{3,4})/(\d{1,2})/(\d{1,2})\s*[-－]?\s*(\d{1,2}):(\d{2}):(\d{2})(?!\d)'
    def normalized(match):
        y,mo,d,h,mi,s=match.groups()
        try:
            return datetime(int(y)+(1911 if len(y)==3 else 0),int(mo),int(d),int(h),int(mi),int(s)).strftime('%Y/%m/%d %H:%M:%S')
        except ValueError:
            return None
    if '交易明細' in t and re.search(r'臺幣活(?:存帳戶明細|期存款)',t):
        # Scope the expanded detail to its own immediately preceding row.
        entries=list(re.finditer(r'IATM轉入\$('+number+r')(?![\d.,])',t))
        selected=[]
        for i,entry in enumerate(entries):
            block=t[entry.end():entries[i+1].start() if i+1<len(entries) else len(t)]
            sender=re.search(r'轉出帳號[^\d\n]*(\d{3})[^\n]*\n+(\d{8,20})(?=\n|$)',block)
            times=list(re.finditer(r'交易時間\s*'+stamp,block))
            if sender and len(times)==1 and normalized(times[0]):
                selected.append((entry[1],sender[2][-4:],normalized(times[0])))
        header=t[:entries[0].start()] if entries else ''
        payees=re.findall(r'(?m)^(\d{8,20})$',header)
        if len(selected)!=1 or len(set(payees))!=1:
            return None
        amount,payer,when=selected[0]
        return dict(amount=str(money(amount.replace(',',''),positive=True)),when=when,
                    payer_tail=payer,bank=None,payee_tail=payees[0][-5:],fee=None)
    # The postal mobile web slip often omits all left-column labels. Require
    # the full segmented payer, bank/account, transaction reference and date.
    senders=re.findall(r'(?m)^[|｜]?(\d{6}-\d{7}-\d)(?=\n|$)',t)
    payees=re.findall(r'(?m)^016高雄銀行\n(\d{8,20})(?=\n|$)',t)
    references=re.findall(r'(?m)^\d{7}TR\d{6,16}(?=\n|$)',t)
    times=list(re.finditer(stamp,t))
    dates=re.findall(r'(?m)^(\d{3,4}/\d{1,2}/\d{1,2})$',t)
    if (len(set(senders))!=1 or len(set(payees))!=1 or len(references)!=1
            or len(times)!=1 or not normalized(times[0]) or not dates
            or '跨行' not in t or re.search(r'餘額|可用|預約',t)):
        return None
    # Standalone dates must agree with the actual transaction date.
    when=normalized(times[0])
    try:
        for value in dates:
            y,mo,d=value.split('/')
            if datetime(int(y)+(1911 if len(y)==3 else 0),int(mo),int(d)).strftime('%Y/%m/%d')!=when[:10]:
                return None
    except ValueError:
        return None
    amounts=re.findall(r'(?m)^(?:轉帳金額[:：]?)?\$?('+number+r')(?=\n|$)',t)
    return dict(amount=str(money(amounts[0].replace(',',''),positive=True)) if len(set(amounts))==1 else None,
                when=when,payer_tail=senders[0].replace('-','')[-4:],bank='高雄銀行',
                payee_tail=payees[0][-5:],fee=None)


def parse_receipt(raw):
    t = unicodedata.normalize('NFKC', raw)
    # Narrow label corrections seen on small mobile receipts. Do not replace
    # digits or guess account characters/amounts from the bank template.
    t = re.sub(r'(?m)^(\s*)塌入(帳[號号]|戶名)', r'\1轉入\2', t)
    t = re.sub(r'(?m)^(\s*)塌出(帳[號号])', r'\1轉出\2', t)
    t = re.sub(r'(?m)^(\s*)手[續疆][費綿習旨](?=\s|[:：]|\$|\d|$)', r'\1手續費', t)
    # Translate only explicit receipt labels/status headings, not arbitrary prose.
    aliases = (
        (r'(?:Transfer|Transaction)\s*(?:successful|success|completed)', '轉帳成功'),
        (r'(?:Transfer|Transaction)\s*(?:failed|cancelled|scheduled|pending)', '交易失敗'),
        (r'(?:Transfer|Transaction)\s*(?:date\s*(?:and\s*)?time|date|time)', '交易日期'),
        (r'(?:Transfer\s*amount|Transaction\s*amount|Amount)', '轉帳金額'),
        (r'(?:From\s*account|Debit\s*account|Payer\s*account)', '轉出帳號'),
        (r'(?:To\s*account|Credit\s*account|Recipient\s*account)', '轉入帳號'),
        (r'(?:Recipient\s*bank|Receiving\s*bank)', '收款銀行'),
        (r'(?:Handling\s*fee|Transfer\s*fee|Fee)', '手續費'),
    )
    for label, replacement in aliases:
        t=re.sub(r'(?im)^\s*'+label+r'(?=\s|[:：]|$)',replacement,t)
    t = re.sub(r'[ \t\u3000]+', '', t)
    # This is a navigation button on the deposit history screen, not the
    # status of its expanded incoming transaction.
    t = t.replace('預約轉帳管理', '')
    number = r'(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{1,2})?'
    # This bank layout has no 金額 label: amount, bank name, 016-account.
    # Low-resolution Chinese labels can be unreadable while digits survive.
    # Accept only a comma-grouped amount plus this exact receiving-account
    # structure as a *pending* receipt; no settlement or missing fields inferred.
    header_candidates = re.findall(r'(?m)^([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?)\n(?:[^\n\d]{1,24}\n){1,2}(016)[-－]([0-9]{8,20})(?=\n|$)', t)
    header_digits = header_candidates[0] if len(set(header_candidates)) == 1 else None
    if '匯款辨識' in t or re.search(r'轉帳失敗|匯款失敗|交易失敗|交易取消|匯款取消|預約轉帳|尚未完成|(?:轉帳|交易|匯款)(?:未完成|處理中)', t):
        return None
    detailed = detail_receipt(t)
    if detailed is not None or ('交易明細' in t and re.search(r'臺幣活(?:存帳戶明細|期存款)',t)):
        return detailed
    if not header_digits and not re.search(r'轉帳|匯款|轉出|轉入|付款金額|收款資訊', t):
        return None  # Do not interpret screenshots of the bot or ordinary photos.
    bank_detail=all(label in t for label in ('轉帳日期','轉帳金額','跨行交易序號','收款行回覆戶名'))
    if not header_digits and not bank_detail and not re.search(r'成功|完成|交易明細|交易結果', t):
        return None
    # Standalone 金額 is used by single-transfer receipts. Anchor it to a
    # line/colon so 手續費金額 and 可用餘額 cannot become the transfer amount.
    currency=r'(?:NT\$|NTD|TWD|新臺幣|新台幣|\$)'
    amounts = re.findall(r'(?:轉帳金額|匯款金額|交易金額|轉出金額|付款金額|(?m:^金額)[:：]|(?m:^金額)(?=\n))(?:\((?:NT\$|NTD|TWD|新臺幣|新台幣|元)\))?[:：]?\s*'+currency+r'?\s*(' + number + r')(?![0-9.,])', t, re.I)
    # Successful-transfer screens may show only a currency-prefixed amount.
    # Bind it to the success heading, never balances or notification amounts.
    amounts += re.findall(r'(?:已成功轉帳|轉帳成功|交易成功|匯款成功|轉帳(?:已)?完成|匯款完成)\s*'+currency+r'\s*(' + number + r')(?![0-9.,])',t,re.I)
    # Green bank screens can lose the amount label while retaining yellow
    # TWD digits. Require the bank-code/account/time layout, not an isolated
    # currency amount in a notification, balance or bot message.
    green_layout = (re.search(r'(?:轉入行[庫應][:：]?016[^\n]*|(?m:^[^\d\n]{0,12}016高雄銀行))\n',t)
                    and re.search(r'轉入帳[號号][:：]?\s*\d{8,20}(?=\n|$)',t)
                    and re.search(r'交易時間[:：]?\s*\d{4}[/.-]\d{1,2}[/.-]\d{1,2}\s*\d{1,2}:\d{2}:\d{2}',t))
    if not amounts and green_layout:
        for line in t.splitlines():
            if not re.search(r'手續費|餘額|可用|備註',line):
                amounts += re.findall(r'TWD('+number+r')(?![0-9.,])',line,re.I)
    # Some bank apps put a large, unlabelled amount immediately above the
    # receiving bank/account. Require this exact structure, never first-number.
    if not amounts:
        amounts = re.findall(r'(?m)^(' + number + r')\n(?:[^\n\d]{1,20}銀行)\n\d{3}[-－]\d{8,20}(?=\n|$)', t)
    if header_digits:
        amounts.append(header_digits[0])
    amount = None
    normalized_amounts=set()
    for candidate in amounts:
        try:
            normalized_amounts.add(str(money(candidate.replace(',', ''), positive=True)))
        except CreditError:
            normalized_amounts.add(None)
    if len(normalized_amounts)==1:
        amount=next(iter(normalized_amounts))
    when = None
    dates = re.findall(r'(?<!\d)(\d{3,4})[/年.-](\d{1,2})[/月.-](\d{1,2})日?(?:\([一二三四五六日天]\))?\s*(上午|下午|AM|PM)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?', t,re.I)
    # Repeated dates (e.g. notification and detail) are fine only if equal.
    if dates:
        normalized_dates=set()
        for y,mo,day,prefix,h,mi,sec,suffix in dates:
            try:
                year=int(y)+(1911 if len(y)==3 else 0)
                period=(prefix or suffix).upper();hour=int(h)
                if prefix and suffix and prefix.upper()!=suffix.upper():raise ValueError()
                if period:
                    if not 1<=hour<=12:raise ValueError()
                    hour=hour%12+(12 if period in ('下午','PM') else 0)
                normalized_dates.add(datetime(year,int(mo),int(day),hour,int(mi),int(sec or 0)).strftime('%Y/%m/%d %H:%M:%S'))
            except ValueError:
                normalized_dates.add(None)
        if len(normalized_dates)==1:when=next(iter(normalized_dates))
    elif not dates:
        date_only = re.findall(r'(?:付款日期|交易日期|轉帳日期|匯款日期)[:：]?(\d{3,4})[/年.-](\d{1,2})[/月.-](\d{1,2})日?(?!\d)', t)
        normalized_dates=set()
        for y,mo,day in date_only:
            try:
                year = int(y) + (1911 if len(y) == 3 else 0)
                normalized_dates.add(datetime(year, int(mo), int(day)).strftime('%Y/%m/%d'))
            except ValueError:
                normalized_dates.add(None)
        if len(normalized_dates)==1:when=next(iter(normalized_dates))
    def section(label, stop):
        m = re.search(label + r'[:：]?\s*(.*?)(?=' + stop + r'|$)', t, re.S)
        return m[1] if m else ''
    payer = section(r'(?:轉出帳[號号戶]|付款(?:人)?帳[號号戶]|扣款帳[號号戶]|我的帳[號号戶]|自[己已]帳[號号戶])', r'餘額|轉入銀行|收款銀行|(?:轉入|收款(?:人)?|存入)帳[號号戶]|手續費|轉入戶名|收款資訊|交易序號|交易日期|轉帳日期|轉帳金額|可用')
    payee = section(r'(?:收款資訊|轉入對象|(?:轉入|收款(?:人)?|存入)帳[號号戶])', r'轉入戶名|收款戶名|收款人戶名|戶名|手續費|備註|留言|展開|交易序號|交易日期|轉帳日期|轉帳金額|匯款金額|金額|別名|我的帳[號号戶]|自[己已]帳[號号戶]|扣款帳[號号戶]|付款(?:人)?帳[號号戶]|轉出帳[號号戶]')
    bank_section = section(r'(?:轉入銀行|收款銀行|轉入行[庫應])(?:代碼)?', r'(?:轉入|收款(?:人)?|存入)帳[號号戶]|戶名|別名|手續費|轉帳金額|交易序號|交易日期|轉帳日期|備註')
    def tail(block, n):
        groups = re.findall(r'[0-9*＊•●xX-]{' + str(n) + r',}', block)
        # Hyphens separate visible account digits, including 96-2-00. Keep
        # masking characters so a hidden digit cannot be joined into a tail.
        groups = [v.replace('-', '') for v in groups]
        candidates = [v[-n:] for v in groups if re.search(r'\d{' + str(n) + r'}$', v)]
        return candidates[0] if len(set(candidates)) == 1 else None
    banks = re.findall(r'(?:臺灣|台灣|永豐|中國信託|台新|國泰世華|玉山|凱基|三信|第一|合作金庫|華南|彰化|兆豐|台北富邦|臺北富邦|新光|聯邦|遠東|元大|上海|土地|台中|高雄|王道|星展|渣打|滙豐|匯豐)(?:商業)?銀行|中華郵政|郵局|LINEBank', bank_section or payee)
    if not banks and green_layout and (re.fullmatch(r'016[^\d\n]{0,20}\n?',bank_section) or '016高雄銀行' in t):
        banks=['高雄銀行']
    if not banks and re.search(r'(?:^|\n|\()016\)?[^\d\n]{0,20}\n?[0-9*＊]{8,20}(?=\n|$)',bank_section or payee):
        banks=['高雄銀行']
    header = re.search(r'(?m)^' + number + r'\n([^\n\d]{1,20}銀行)\n(\d{3})[-－](\d{8,20})(?=\n|$)', t)
    if header and not payee:
        payee = header[3]
        if not banks:
            banks = [header[1]]
    if header_digits and not payee:
        payee = header_digits[2]
        if not banks:
            banks = ['高雄銀行']
    fees = re.findall(r'手續費(?:金額)?(?:\((?:元|NTD|TWD|NT\$)\))?[:：]?\s*'+currency+r'?\s*(' + number + r')(?![0-9.,])', t,re.I)
    if re.search(r'免(?:收)?手續費|手續費[:：]?(?:免費|免收)',t):fees.append('0')
    normalized_fees=set()
    for candidate in fees:
        try:
            normalized_fees.add(str(money(candidate.replace(',', ''))))
        except CreditError:
            normalized_fees.add(None)
    fee=next(iter(normalized_fees)) if len(normalized_fees)==1 else None
    return dict(amount=amount, when=when, payer_tail=tail(payer, 4),
                bank=banks[0] if len(set(banks)) == 1 else None,
                payee_tail=tail(payee, 5), fee=fee)


def merge_receipt_fields(first, second):
    """Fill missing fields from independent parses; conflicting values stay unknown."""
    if first is None:
        return second
    if second is None:
        return first
    return {key: (first.get(key) or second.get(key))
            if not (first.get(key) and second.get(key) and first[key] != second[key])
            else None for key in first}


def green_receipt_image(image):
    """Isolate one green bank panel and retain its white transaction details.

    Color geometry alone never validates a receipt. Existing status/field
    parsing still applies; multiple panels are deliberately not selected.
    """
    from PIL import Image, ImageOps
    from statistics import median
    probe=image.copy()
    probe.thumbnail((320,800))
    pixels=probe.load(); bands=[]; active=[]
    for y in range(probe.height):
        xs=[x for x in range(probe.width) if
            pixels[x,y][1]>90 and pixels[x,y][0]<pixels[x,y][1]*.9
            and pixels[x,y][2]<pixels[x,y][1]*.95]
        if len(xs)>=probe.width*.22:
            active.append((y,min(xs),max(xs)+1))
        elif active:
            bands.append(active);active=[]
    if active:bands.append(active)
    bands=[b for b in bands if len(b)>=max(35,probe.height*.10)]
    if len(bands)!=1:return None
    band=bands[0]; left=int(median(v[1] for v in band));right=int(median(v[2] for v in band))
    top=band[0][0];bottom=band[-1][0]+1;height=bottom-top
    if not .65<=height/max(1,right-left)<=1.8:return None
    sx=image.width/probe.width;sy=image.height/probe.height
    box=(max(0,round(left*sx)),max(0,round((top-height*.15)*sy)),
         min(image.width,round(right*sx)),min(image.height,round((bottom+height)*sy)))
    crop=image.crop(box)
    # Keep original color on the first pass: aggressive channel subtraction
    # erases yellow amount labels and changes tiny account digits. The OCR
    # fallback already supplies a separate grayscale/contrast pass.
    return crop


def postal_receipt_image(image):
    """Isolate a blue table header plus its thin vertical border in LINE.

    A color match only chooses the OCR area. The strict postal parser still
    requires sender, recipient, reference and time. Multiple panels are left
    untouched rather than silently choosing one transaction.
    """
    probe=image.copy();probe.thumbnail((440,1000))
    pixels=probe.load();bands=[];active=[]
    def blue(x,y):
        r,g,b=pixels[x,y]
        return b>140 and g>100 and r<g*.75 and b>g*.95
    for y in range(probe.height):
        xs=[x for x in range(probe.width) if blue(x,y)]
        if len(xs)>=probe.width*.22:
            active.append((y,min(xs),max(xs)+1))
        elif active:
            bands.append(active);active=[]
    if active:bands.append(active)
    candidates=[]
    for band in bands:
        if not 3<=len(band)<=probe.height*.06:continue
        left=round(sum(row[1] for row in band)/len(band));right=round(sum(row[2] for row in band)/len(band))
        top=band[0][0];bottom=band[-1][0]+1
        border=[y for y in range(top) if any(blue(x,y) for x in range(max(0,left-2),min(left+3,probe.width)))]
        if len(border)<probe.height*.12:continue
        start=min(border)
        if not 1<=(bottom-start)/max(1,right-left)<=3:continue
        candidates.append((left,start,right,min(probe.height,bottom+round((right-left)*.12))))
    if len(candidates)!=1:return None
    left,top,right,bottom=candidates[0];sx=image.width/probe.width;sy=image.height/probe.height
    return image.crop((max(0,round((left-2)*sx)),max(0,round((top-round((right-left)*.12))*sy)),min(image.width,round((right+2)*sx)),min(image.height,round(bottom*sy))))


def ocr_image(data):
    from PIL import Image, ImageOps, ImageFilter, ImageStat
    if not data or len(data) > MAX_BYTES:
        raise CreditError('圖片太大，請傳8MB以下的銀行原始截圖。')
    # Serialize expensive OCR on the existing 512Mi service; no background job.
    if not OCR_LOCK.acquire(blocking=False):
        raise CreditError('正在辨識另一張圖片，請稍後重傳；本次未加帳。')
    try:
        deadline = time.monotonic() + 28
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > 12_000_000:
                raise CreditError('圖片尺寸太大，請傳銀行原始截圖。')
            image = ImageOps.exif_transpose(source).convert('RGB')
            green=green_receipt_image(image)
            if green is not None:image=green
            else:
                postal=postal_receipt_image(image)
                if postal is not None:image=postal
            image.thumbnail((1800, 2400))
            # Small LINE originals need scaling before Chinese segmentation,
            # not only after an initial failed pass. Keep memory bounded.
            scale = min(1200 / image.width, 2400 / image.height, 4 if green is not None else 3)
            if scale > 1:
                image = image.resize((round(image.width * scale), round(image.height * scale)), Image.Resampling.LANCZOS)
            with tempfile.TemporaryDirectory(prefix='remittance-') as tmp:
                path = os.path.join(tmp, 'receipt.png')
                image.save(path)
                result = subprocess.run(['tesseract', path, 'stdout', '-l', 'chi_tra+eng', '--psm', '3'],
                                        env=dict(os.environ, OMP_THREAD_LIMIT='1'),
                                        capture_output=True, text=True, timeout=18, check=True)
                fields = parse_receipt(result.stdout)
                if fields is None or any(fields.get(k) is None for k in ('amount','when','payer_tail','bank','payee_tail','fee')):
                    # Compact two-column layouts benefit from grayscale contrast
                    # and a different segmentation mode. Bound image size/work.
                    gray = ImageOps.autocontrast(ImageOps.grayscale(image))
                    # Dark-mode bank apps need a light background on the
                    # alternate pass; keep the original parse for conflict checks.
                    if ImageStat.Stat(gray.resize((64,64))).mean[0]<110:
                        gray=ImageOps.invert(gray)
                    if gray.width < 1200:
                        scale = min(1200 / gray.width, 2400 / gray.height, 2.5)
                        if scale > 1:
                            gray = gray.resize((round(gray.width * scale), round(gray.height * scale)), Image.Resampling.LANCZOS)
                    gray = gray.filter(ImageFilter.SHARPEN)
                    gray.save(path)
                    try:
                        result = subprocess.run(['tesseract', path, 'stdout', '-l', 'chi_tra+eng', '--psm', '6'],
                                                env=dict(os.environ, OMP_THREAD_LIMIT='1'),
                                                capture_output=True, text=True, timeout=8, check=True)
                    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                        return fields
                    second = parse_receipt(result.stdout)
                    conflicts = {k for k in (fields or {}) if fields.get(k) and
                                 (second or {}).get(k) and fields[k] != second[k]}
                    fields = merge_receipt_fields(fields, second)
                    # Chinese-only recognition helps labels that the mixed
                    # model treats as Latin text. Never overwrite disagreement.
                    remaining = deadline - time.monotonic()
                    if (fields is None or any(fields.get(k) is None and k not in conflicts for k in ('amount','when','payer_tail','bank','payee_tail','fee'))) and remaining >= 1:
                        try:
                            result = subprocess.run(['tesseract', path, 'stdout', '-l', 'chi_tra', '--psm', '4' if fields and fields.get('amount') else '6'],
                                                    env=dict(os.environ, OMP_THREAD_LIMIT='1'),
                                                    capture_output=True, text=True, timeout=min(6, remaining), check=True)
                            third = parse_receipt(result.stdout)
                            conflicts.update(k for k in (fields or {}) if fields.get(k) and
                                             (third or {}).get(k) and fields[k] != third[k])
                            fields = merge_receipt_fields(fields, third)
                            if fields:
                                for key in conflicts:
                                    fields[key] = None
                        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                            pass
                return fields
    except CreditError:
        raise
    except Exception:
        raise CreditError('圖片暫時無法辨識，請改傳清楚的銀行原始截圖；本次未加帳。') from None
    finally:
        OCR_LOCK.release()


def download_image(message_id, token):
    import urllib.request
    if not re.fullmatch(r'[0-9]{1,40}', str(message_id)) or not token:
        raise CreditError('無法讀取圖片訊息。')
    request = urllib.request.Request('https://api-data.line.me/v2/bot/message/' + message_id + '/content',
                                     headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=10) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise CreditError('圖片超過8MB，請縮小後重傳；本次未加帳。')
    return data


class Remittances:
    def __init__(self, service):
        self.service = service

    def _account(self, cur, group, user, admin):
        account = self.service._account(cur, group)
        if account['customer'] not in CUSTOMERS and not ledger_only(account['customer']):
            raise CreditError('匯款辨識僅開放軒及小余自助群。')
        if not ledger_only(account['customer']):
            can_buy(cur, account, user, admin)
        return account

    def allowed(self, group, user, admin):
        if not re.fullmatch(r'group:C[0-9a-fA-F]{32}', str(group)):
            return False
        conn = self.service.get_db()
        try:
            with conn.cursor(cursor_factory=self.service.dict_cursor) as cur:
                cur.execute('SELECT * FROM group_credit_accounts WHERE group_id=%s', (group,))
                account = cur.fetchone()
                if not account or (account['customer'] not in CUSTOMERS and not ledger_only(account['customer'])):
                    return False
                if not ledger_only(account['customer']):
                    can_buy(cur, account, user, admin)
                return True
        finally:
            conn.close()

    def recent(self, group, user, admin, event_id=None, reference=None):
        conn = self.service.get_db()
        try:
            with conn.cursor(cursor_factory=self.service.dict_cursor) as cur:
                self._account(cur, group, user, admin)
                cur.execute('''SELECT order_no,reason,kind FROM group_credit_events
                    WHERE group_id=%s AND kind=ANY(%s)
                    AND (%s IS NULL OR event_id=%s) AND (%s IS NULL OR order_no=%s)
                    ORDER BY created_at DESC LIMIT 5''',
                            (group, list(KINDS), event_id, event_id, reference, reference))
                return [dict(json.loads(r['reason']), reference=r['order_no'], state=r['kind']) for r in cur.fetchall()]
        finally:
            conn.close()

    def save(self, group, user, event, admin, data, fields):
        group_context(group); validate_identity(user, event)
        clean = {k: fields.get(k) for k in ('amount','when','payer_tail','bank','payee_tail','fee')}
        digest = hashlib.sha256(data).hexdigest()
        fingerprint = None
        # Timestamp, amount and both account tails must all match for the
        # semantic duplicate rule; missing fields never become wildcard matches.
        if (all(clean.get(k) for k in ('amount','when','payer_tail','payee_tail'))
                and re.fullmatch(r'\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}', clean['when'])):
            fingerprint = hashlib.sha256(json.dumps([clean[k] for k in ('amount','when','payer_tail','payee_tail')]).encode()).hexdigest()
        clean.update(image_hash=digest, fingerprint=fingerprint)
        conn = self.service.get_db()
        try:
            with conn.cursor(cursor_factory=self.service.dict_cursor) as cur:
                account = self._account(cur, group, user, admin)
                if account['customer']=='小余' and clean.get('payer_tail')=='8428':
                    clean['payer_hint']='小魚常用郵局帳戶（末四碼8428）；仍須核對本筆實際入帳。'
                # Fixed lock ordering prevents duplicate receipts across groups.
                for key in sorted({digest, fingerprint} - {None}):
                    cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', ('remittance:'+key,))
                cur.execute('''SELECT group_id,order_no FROM group_credit_events WHERE kind=ANY(%s)
                    AND (reason LIKE %s OR reason LIKE %s OR (group_id=%s AND event_id=%s)) LIMIT 1''',
                            (list(KINDS), '%"image_hash":"'+digest+'"%',
                             '%"fingerprint":"'+fingerprint+'"%' if fingerprint else 'NEVER_MATCH', group, event))
                previous = cur.fetchone()
                if previous:
                    conn.rollback()
                    return dict(duplicate=True, reference=previous['order_no'] if previous['group_id']==group else None)
                reference = 'R' + secrets.token_hex(8).upper()
                self.service._event(cur, group, event, KINDS[0], 0, account['debt'], user,
                                    reason=json.dumps(clean, ensure_ascii=False, separators=(',',':')), order_no=reference)
            conn.commit()
            return dict(clean, reference=reference, state=KINDS[0])
        except Exception:
            conn.rollback(); raise
        finally:
            conn.close()

    def review(self, group, user, event, admin, reference, amount=None, void=False, confirm_new=False):
        group_context(group); validate_identity(user, event)
        if not admin:
            raise CreditError('⛔ 只有管理員可以核對銀行入帳或作廢匯款。')
        if not re.fullmatch('R[0-9A-F]{16}', reference):
            raise CreditError('匯款編號格式不正確。')
        conn = self.service.get_db()
        try:
            with conn.cursor(cursor_factory=self.service.dict_cursor) as cur:
                account = self._account(cur, group, user, admin)
                cur.execute('''SELECT * FROM group_credit_events WHERE group_id=%s
                    AND order_no=%s AND kind=ANY(%s) FOR UPDATE''', (group, reference, list(KINDS)))
                row = cur.fetchone()
                if not row:
                    raise CreditError('找不到本群匯款編號，不可跨群入帳。')
                if row['kind'] != KINDS[0]:
                    raise CreditError('這筆匯款已核對或作廢，不會再加帳；請查 /記帳紀錄。')
                info = json.loads(row['reason'])
                if not void:
                    value = money(amount, positive=True)
                    if info.get('amount') and value != money(info['amount'], positive=True):
                        raise CreditError('確認金額與辨識金額不同，本次未加帳。請核對銀行後手動收款，並將此紀錄作廢。')
                    when=info.get('when')
                    # Serialize confirmations of separately uploaded copies, including
                    # receipts whose OCR was incomplete at image-save time.
                    if when and re.fullmatch(r'\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}',when):
                        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('remittance-review:'+when+':'+str(value),))
                        cur.execute('''SELECT group_id,reason FROM group_credit_events
                            WHERE kind='remittance_confirmed' AND reason::jsonb->>'when'=%s''',(when,))
                        for prior in cur.fetchall():
                            old=json.loads(prior['reason'])
                            if money(old.get('confirmed_amount') or old.get('amount') or '0') != value:
                                continue
                            if any(info.get(k) and old.get(k) and info[k]!=old[k] for k in ('payer_tail','payee_tail')):
                                continue
                            raise CreditError('同一匯款時間及金額已有入帳紀錄，本次未加帳；請查 /記帳紀錄。')
                    # Equal amounts alone are not duplicate evidence. Only linked
                    # bank metadata can supply a matching transfer time/payer tail;
                    # never substitute ledger creation time or the receiving account.
                    cur.execute('''SELECT e.order_no,r.reason AS receipt_reason FROM group_credit_events e
                        JOIN group_credit_events r ON r.group_id=e.group_id
                            AND r.kind='remittance_confirmed'
                            AND CASE WHEN r.kind='remittance_confirmed'
                                THEN r.reason::jsonb->>'ledger_reference' END=e.order_no
                        WHERE e.group_id=%s AND e.kind=ANY(%s) AND e.amount=%s
                        AND e.created_at BETWEEN %s::timestamptz-interval '24 hours'
                                              AND %s::timestamptz+interval '24 hours'
                        AND NOT EXISTS(SELECT 1 FROM group_credit_events r WHERE r.group_id=e.group_id
                            AND r.kind='calculator_reversal' AND r.child_orders @> jsonb_build_array(e.event_id))
                        ORDER BY e.created_at''',
                        (group,['calculator','payment','adjust_credit'],-value,row['created_at'],row['created_at']))
                    candidates=[]
                    for candidate in cur.fetchall():
                        matches=duplicate_hint_conditions(info,json.loads(candidate['receipt_reason']))
                        if matches:candidates.append(dict(candidate,matched_fields=matches))
                    candidates=candidates[:3]
                    if candidates and not confirm_new:
                        raise CreditError('找到同金額且'+ '／'.join(sorted({k for c in candidates for k in c['matched_fields']}))+
                            '相同的加帳紀錄：'+ '、'.join(r['order_no'] for r in candidates)+
                            '。本次未加帳，請先核對；若確定是另一筆新匯款，輸入：\n/匯款入帳 '+reference+' '+str(value)+' 確認新款')
                    from ledger_controls import write
                    result = write(self.service, cur, account, user, 'remittance-credit:'+reference,
                                   -value, '管理員已核對銀行入帳 '+reference, kind='payment', source=[row['event_id']])
                    info['ledger_reference'] = result['record_id']
                    info['confirmed_amount']=str(value)
                    info['manual_fields']=[k for k in ('amount','when','payee_tail') if not info.get(k)]
                    info['distinct_payment_confirmed']=bool(candidates and confirm_new)
                else:
                    result = dict(void=True)
                    # Zero-amount decision event keeps an immutable audit trail.
                    self.service._event(cur, group, 'remittance-void:'+reference, 'remittance_decision',
                                        0, account['debt'], user, reason='管理員作廢 '+reference)
                info['reviewed_by'] = user
                cur.execute('''UPDATE group_credit_events SET kind=%s,reason=%s
                    WHERE group_id=%s AND event_id=%s''',
                            (KINDS[2] if void else KINDS[1], json.dumps(info,ensure_ascii=False,separators=(',',':')),group,row['event_id']))
            conn.commit()
            return dict(result, reference=reference,
                        receipt=dict(info,reference=reference,state=KINDS[2] if void else KINDS[1]))
        except Exception:
            conn.rollback(); raise
        finally:
            conn.close()


def receipt_text(r):
    state = {'remittance_pending':'待核對', 'remittance_confirmed':'已核對入帳', 'remittance_void':'已作廢'}[r['state']]
    def value(k):
        return r.get(k) or '未辨識，請人工核對'
    lines = [f'【匯款辨識｜{state}】', '金額：'+value('amount')+' 元', '時間：'+value('when'),
             '付款末四碼：'+value('payer_tail'), '收款：'+value('bank')+'／末五碼 '+value('payee_tail'),
             '手續費：'+value('fee')+' 元', '編號：'+r['reference']]
    if r.get('payer_hint'):
        lines += ['付款帳戶提示：'+r['payer_hint']]
    if r.get('confirmed_amount'):
        lines += ['管理員核對實收：'+r['confirmed_amount']+' 元']
    if r['state']==KINDS[0]:
        lines += ['銀行入帳：尚未核對（不會自動加帳）', '辨識不完整也可由管理員核對銀行後輸入實收金額；已手動加帳請勿重複操作。', '管理員確認銀行已入帳後輸入：',
                  '/匯款入帳 '+r['reference']+' '+(r.get('amount') or '實收金額')]
    return '\n'.join(lines)


def sync_receipts(records, group, ns):
    """Best effort mirror; PostgreSQL remains the durable source of truth."""
    try:
        import gspread
        with SHEET_LOCK:
            book = ns['spreadsheet']
            try:
                sheet = book.worksheet('匯款核對')
            except gspread.WorksheetNotFound:
                sheet = book.add_worksheet(title='匯款核對', rows=1000, cols=11)
                sheet.append_row(['編號','群組','金額','交易時間','付款末四碼','收款銀行','收款末五碼','手續費','狀態','入帳編號','說明'],value_input_option='RAW')
            references = sheet.col_values(1)
            for snapshot in records:
                # A delayed image reply must not overwrite a newer bank review
                # in the mirror. Re-read under this process's sheet write lock.
                if 'get_db' in ns:
                    latest = service_for(ns).recent(group,ns['_remittance_user'],True,
                                                    reference=snapshot['reference'])
                    if not latest:
                        continue
                    r = latest[0]
                else:
                    r = snapshot
                values = [r['reference'], group, r.get('confirmed_amount') or r.get('amount') or '', r.get('when') or '',
                          r.get('payer_tail') or '', r.get('bank') or '', r.get('payee_tail') or '',
                          r.get('fee') or '', {KINDS[0]:'待核對',KINDS[1]:'已核對入帳',KINDS[2]:'已作廢'}[r['state']],
                          r.get('ledger_reference') or '', '管理員核對實收；原辨識缺漏：'+','.join(r['manual_fields']) if r.get('manual_fields') else '截圖辨識不代表銀行已入帳']
                if r['reference'] in references:
                    row = references.index(r['reference'])+1
                    sheet.update(range_name=f'A{row}:K{row}',values=[values],value_input_option='RAW')
                else:
                    sheet.append_row(values,value_input_option='RAW'); references.append(r['reference'])
        return True
    except Exception as exc:
        print('REMITTANCE_SHEET_PENDING', type(exc).__name__, flush=True)
        return False


def service_for(ns):
    return Remittances(GroupCredit(ns['get_db'],ns['RealDictCursor'],ns['find_product'],
                                  ns['create_order_no'],ns['split_text_chunks']))


def handle_image(event, ns):
    group, user = ns['get_context_id'](event), ns['get_operator'](event)
    ns = dict(ns, _remittance_user=user)
    service = service_for(ns)
    try:
        admin = ns['is_admin'](user)
        if not service.allowed(group, user, admin):
            return
        event_id = str(event.message.id)
        existing = service.recent(group,user,admin,event_id)
        if existing:
            ns['reply'](event,'此圖片訊息已處理，不會重複加帳。\n'+receipt_text(existing[0]))
            sync_receipts(existing,group,ns); return
        data = download_image(event_id, ns['CHANNEL_ACCESS_TOKEN'])
        fields = ocr_image(data)
        if fields is None:
            ns['reply'](event, '未辨識到匯款資料；本次未建立紀錄、未加帳。請傳銀行原始清晰截圖，避免使用聊天室翻拍或縮圖。')
            return
        saved = service.save(group,user,event_id,admin,data,fields)
        if saved.get('duplicate'):
            ns['reply'](event,'⚠️ 此截圖或相同交易已登記，不會再次建立或加帳。'+
                        ('\n原編號：'+saved['reference'] if saved.get('reference') else '\n請管理員核對原紀錄。')); return
        ns['reply'](event, receipt_text(saved))
        sync_receipts([saved], group, ns)
    except CreditError as exc:
        ns['reply'](event,str(exc))
    except Exception as exc:
        print('REMITTANCE_IMAGE_ERROR',type(exc).__name__,flush=True)
        ns['reply'](event,'匯款辨識暫時無法完成；不會自動加帳。請稍後用 /匯款查詢 核對紀錄。')


def handle_text(event, ns):
    parts = event.message.text.strip().split()
    if not parts or parts[0] not in COMMANDS:
        return False
    group, user = ns['get_context_id'](event), ns['get_operator'](event)
    ns = dict(ns, _remittance_user=user)
    service = service_for(ns)
    try:
        admin = ns['is_admin'](user)
        if not service.allowed(group,user,admin):
            return False
        if parts[0]=='/匯款查詢':
            if len(parts)>2 or (len(parts)==2 and not re.fullmatch('R[0-9A-F]{16}',parts[1])):
                raise CreditError('格式：/匯款查詢（最近5筆）；或 /匯款查詢 編號。')
        else:
            void = parts[0]=='/匯款作廢'
            confirm_new=not void and len(parts)==4 and parts[3]=='確認新款'
            if (void and len(parts)!=2) or (not void and len(parts)!=3 and not confirm_new):
                raise CreditError('格式：/匯款入帳 編號 金額；或 /匯款作廢 編號。僅管理員可操作。')
            result = service.review(group,user,str(event.message.id),admin,parts[1],
                                    parts[2] if not void else None,void,confirm_new=confirm_new)
            if void:
                ns['reply'](event,'已作廢匯款 '+parts[1]+'，未調整帳款。')
            else:
                from receipt_cards import reply_calculator
                reply_calculator(event,result,ns)
            sync_receipts([result['receipt']],group,ns)
            return True
        records = service.recent(group,user,admin,reference=parts[1] if len(parts)==2 else None)
        ns['reply'](event,'\n\n'.join(receipt_text(r) for r in records) if records else '本群沒有匯款辨識紀錄。')
        sync_receipts(records,group,ns)
    except CreditError as exc:
        ns['reply'](event,str(exc))
    except Exception as exc:
        print('REMITTANCE_REVIEW_ERROR',type(exc).__name__,flush=True)
        ns['reply'](event,'匯款處理結果請先查 /匯款查詢 及 /記帳紀錄，勿另行手動重複加帳。')
    return True

