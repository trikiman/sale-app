'''Pure local observation adapter; never invokes network or Telegram.'''
from decimal import Decimal, InvalidOperation
import math
import re
from urllib.parse import urlsplit

_PRICE = re.compile(r'\s*([0-9]+(?:[ \u00a0\u202f][0-9]{3})*)(?:[,.]([0-9]{1,2}))?\s*(?:₽|руб\.?|р\.?)?\s*(?:/\s*(кг|шт))?\s*', re.I)

def _money(value):
    if not isinstance(value, str):
        return None
    m = _PRICE.fullmatch(value)
    if not m:
        return None
    try:
        amount = Decimal(re.sub(r'\s+', '', m[1]) + ('.' + m[2] if m[2] else ''))
    except InvalidOperation:
        return None
    return (amount, (m[3] or '').casefold()) if amount.is_finite() and amount > 0 else None

def _identity(raw):
    pid = raw.get('id')
    if not isinstance(pid, str) or not pid.isascii() or not pid.isdecimal() or len(pid) > 19 or not pid.strip('0'):
        return None
    try:
        u = urlsplit(raw.get('url') or '')
        if u.scheme != 'https' or u.hostname not in ('vkusvill.ru', 'www.vkusvill.ru') or u.username or u.password or u.port or u.query or u.fragment:
            return None
    except (ValueError, TypeError):
        return None
    match = re.search(r'-(\d+)/?$', u.path) or re.search(r'(\d+)\.html$', u.path)
    return pid if u.path.startswith('/goods/') and match and match[1] == pid else None

def observe_dom_batch(raw_products, sale_type, observed_monotonic_ns, *, trusted, observed_at, db_path, parse_stock, category_db, emit=None):
    '''Emit only trusted positive observations. Pagination is heuristic: no end-of-sale proof.'''
    if sale_type not in ('red', 'yellow') or trusted is not True or not isinstance(raw_products, list):
        return None
    if type(observed_monotonic_ns) is not int or observed_monotonic_ns < 0:
        raise ValueError('invalid observation clock')
    if type(observed_at) not in (int,float) or not math.isfinite(observed_at) or observed_at <= 0:
        raise ValueError("invalid observation wall time")
    catalog = category_db.get('products', {}) if isinstance(category_db, dict) else {}
    catalog = catalog if isinstance(catalog, dict) else {}
    validated = {}
    conflicts = set()
    for raw in raw_products:
        if not isinstance(raw, dict) or raw.get('type') != sale_type:
            continue
        pid = _identity(raw)
        name = raw.get('name')
        curr_term, old_term = _money(raw.get('currentPrice')), _money(raw.get('oldPrice'))
        if curr_term is None or old_term is None or curr_term[1] != old_term[1]:
            continue
        curr, old = curr_term[0], old_term[0]
        text = raw.get('stockText')
        if not pid or not isinstance(name, str) or not name.strip() or curr is None or old is None or curr >= old:
            continue
        if not isinstance(text, str):
            continue
        availability = ' '.join(text.casefold().split())
        if '\u0432 \u043d\u0430\u043b\u0438\u0447\u0438\u0438' not in availability or any(x in availability for x in ('\u043d\u0435 \u043e\u0441\u0442\u0430\u043b\u043e\u0441\u044c','\u043d\u0435\u0442 \u0432 \u043d\u0430\u043b\u0438\u0447\u0438\u0438','\u043d\u0435 \u0432 \u043d\u0430\u043b\u0438\u0447\u0438\u0438')) or re.search(r'\u0432 \u043d\u0430\u043b\u0438\u0447\u0438\u0438\s*[:\-]?\s*(?:\u043d\u0435\u0442|\u043d\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u043d\u043e|\u043d\u0435\u043e\u043f\u0440\u0435\u0434\u0435\u043b\u0435\u043d\u043e|\?)', availability):
            continue
        try:
            stock = parse_stock(text)
            if isinstance(stock, bool) or not math.isfinite(float(stock)) or stock <= 0:
                continue
        except (ValueError, TypeError, OverflowError):
            continue
        meta = catalog.get(pid) or {}
        if not isinstance(meta, dict):
            meta = {}
        group = meta.get('group') or meta.get('category')
        subgroups = meta.get('subgroups')
        subgroup = subgroups[0] if isinstance(subgroups, list) and subgroups and isinstance(subgroups[0], str) else None
        if not isinstance(group, str) or not group.strip():
            rawcat = raw.get('rawCategory')
            group = rawcat.split('//')[0].strip() if isinstance(rawcat, str) else ''
            if any(x in group.casefold().replace('ё','е') for x in ('зелен','красн','желт')):
                group = ''
            subgroup = None
        item = {'id':pid,'name':name.strip(),'currentPrice':format(curr,'f'),'oldPrice':format(old,'f'),'stock':stock,'type':sale_type,'group':group or '', 'category':group or '', 'subgroup':subgroup or '', 'url':raw['url'], 'price_unit':curr_term[1]}
        previous = validated.get(pid)
        if pid in conflicts:
            continue
        if previous is not None:
            # One product ID cannot identify two distinct observed price terms.
            # Never choose the cheapest ambiguous row; drop the conflicted ID.
            same_terms = (curr == Decimal(previous['currentPrice']) and old == Decimal(previous['oldPrice']))
            same_identity = all(item[k] == previous[k] for k in ('name','group','subgroup','url','type','price_unit'))
            if not (same_terms and same_identity):
                conflicts.add(pid)
                validated.pop(pid, None)
            continue
        validated[pid] = item
    if not validated:
        return None
    if emit is None:
        from pathlib import Path
        from backend.favorite_outbox import init_schema, observe_scrape_batch
        if not Path(db_path).is_file():
            raise RuntimeError("configured favorite DB is absent")
        init_schema(db_path)  # idempotent initialization on any process order
        emit = observe_scrape_batch
    return emit(db_path, list(validated.values()), sale_type, observed_monotonic_ns, complete=False, observed_at=observed_at)
