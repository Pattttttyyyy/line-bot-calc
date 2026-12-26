"""Customer-owned inventory stays separate from the public available pool."""
import json

FEIFEI_STATUS = 'reserved_feifei'
SHELL_CODES = frozenset(('貝500', '貝1000', '貝1490', '貝2990'))
NOTE_PREFIX = 'reserved-inventory-v1:'


def sale_stock_status(customer, code):
    if str(customer or '').strip() in ('飛', '飛飛') and code in SHELL_CODES:
        return FEIFEI_STATUS
    return 'available'


def select_sale_stock(cur, product, customer, quantity, excluded_ids=()):
    status = sale_stock_status(customer, product['code'])
    cur.execute('''SELECT id, serial FROM serials
        WHERE product_id = %s AND status = %s AND NOT (id = ANY(%s))
        ORDER BY issue_priority DESC, id
        FOR UPDATE SKIP LOCKED LIMIT %s''',
        (product['id'], status, list(excluded_ids), quantity))
    return cur.fetchall(), status


def sale_reservation_note(items, customer):
    ids = [row['id'] for item in items
           if sale_stock_status(customer, item['product']['code']) == FEIFEI_STATUS
           for row in item['rows']]
    return NOTE_PREFIX + json.dumps(ids) if ids else None


def undo_reserved_ids(note, sold_ids):
    if not note or not note.startswith(NOTE_PREFIX):
        return []  # Historical sales were drawn from available inventory.
    ids = json.loads(note[len(NOTE_PREFIX):])
    if (not isinstance(ids, list) or not ids
            or any(type(i) is not int or i <= 0 for i in ids)
            or len(ids) != len(set(ids)) or not set(ids).issubset(set(sold_ids))):
        raise ValueError('Reserved inventory origin is inconsistent; rollback stopped')
    return ids


def insufficient_stock_message(result):
    pool = '飛飛保留庫存' if result.get('stock_status') == FEIFEI_STATUS else '庫存'
    lines = [f"⚠️ {result['product']['code']} {pool}不足"]
    if 'requested' in result:
        lines.append(f"需要：{result['requested']} 張")
    lines.append(f"目前可用：{result['available']} 張")
    if result.get('stock_status') == FEIFEI_STATUS:
        lines.append('不會自動取用其他可售卡，超出保留額請先確認價格。')
    lines.append('整筆沒有出庫。')
    return '\n'.join(lines)
