"""
Red prices scraper - standalone script
Scrapes "Скоро исчезнут с полок" from VkusVill offers page.
Uses nodriver (CDP) instead of undetected_chromedriver for Chrome 145+ compatibility.
"""
import asyncio
import json
import os
import sys
import shutil
import time
from chrome_stealth import launch_stealth_browser

from utils import normalize_category, parse_stock, clean_price, deduplicate_products, synthesize_discount, save_products_safe, check_vkusvill_available, normalize_stock_unit

# Fix Windows console encoding
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
RED_URL = "https://vkusvill.ru/offers/?F%5B212%5D%5B%5D=284&F%5BDEF_3%5D=1&sf4=Y&statepop"
COOKIES_PATH = os.path.join(BASE_DIR, "data", "cookies.json")


# _find_free_port and _find_chrome moved to chrome_stealth.py


async def _launch_browser():
    """Launch stealth Chrome via shared chrome_stealth module."""
    browser, proc, tmp_profile, _is_temp = await launch_stealth_browser(
        tag="RED", offscreen=True
    )
    return browser, proc, tmp_profile


async def _load_cookies(page):
    if not os.path.exists(COOKIES_PATH):
        print("  [RED] No cookies.json found. Run tech-login from admin panel.")
        return False
    with open(COOKIES_PATH, 'r', encoding='utf-8') as f:
        raw = json.load(f)
    # v1.27 hotfix 2026-05-26: support both legacy and per-phone formats.
    #   Legacy: top-level list of cookie dicts (older nodriver dump).
    #   Per-phone: top-level dict {"cookies": [...], "sessid": ..., "user_id": ...}
    # Extract the cookie list either way so a copy from data/auth/{phone}/cookies.json
    # works as a tech-cookie fallback without manual format conversion.
    if isinstance(raw, dict) and isinstance(raw.get('cookies'), list):
        cookies = raw['cookies']
    elif isinstance(raw, list):
        cookies = raw
    else:
        print(f"  [RED] cookies.json has unexpected shape: {type(raw).__name__}")
        return False
    from nodriver.cdp import network
    ss_map = {
        'Lax': network.CookieSameSite.LAX,
        'Strict': network.CookieSameSite.STRICT,
        'None': network.CookieSameSite.NONE,
    }
    cdp_cookies = []
    for c in cookies:
        cp = network.CookieParam(
            name=c['name'],
            value=c['value'],
            domain=c.get('domain', 'vkusvill.ru'),
            path=c.get('path', '/'),
            secure=c.get('secure', False),
            http_only=c.get('httpOnly', False),
        )
        if 'expiry' in c:
            cp.expires = network.TimeSinceEpoch(c['expiry'])
        if 'sameSite' in c:
            cp.same_site = ss_map.get(c['sameSite'])
        cdp_cookies.append(cp)
    await page.send(network.set_cookies(cdp_cookies))
    print(f"  [RED] Loaded {len(cdp_cookies)}/{len(cookies)} cookies via CDP")
    return len(cdp_cookies) > 0


def _deserialize(val):
    if not isinstance(val, dict) or 'type' not in val:
        return val
    t = val.get('type')
    v = val.get('value')
    if t in ('string', 'number', 'boolean'):
        return v
    if t in ('undefined', 'null'):
        return None
    if t == 'array':
        return [_deserialize(item) for item in (v or [])]
    if t == 'object':
        if isinstance(v, list):
            return {pair[0]: _deserialize(pair[1]) for pair in v if isinstance(pair, (list, tuple)) and len(pair) == 2}
        return v
    return v


async def _js(page, script):
    raw = await page.evaluate(script)
    if isinstance(raw, dict) and 'type' in raw:
        return _deserialize(raw)
    if isinstance(raw, list) and raw and isinstance(raw[0], dict) and 'type' in raw[0]:
        return [_deserialize(item) for item in raw]
    return raw


async def _wait_for_cards(page, timeout_s: float = 45.0, label: str = "") -> int:
    """Wait until the offer page actually renders product cards.

    The scrapers used a fixed ``await asyncio.sleep(10)`` and then counted
    ``.ProductCard``. On this 1-vCPU box that is not enough: the log said
    ``Products visible: False`` / ``Total: 0`` and the run was reported as
    "Not logged in", while the very same URL serves 24 cards in a normal browser.
    Counting too early looks exactly like a dead session — that is why RED kept
    "failing to log in" while GREEN scraped fine with the same cookies.

    Returns the number of cards seen (0 if none appeared within the timeout).
    """
    waited = 0.0
    cards = 0
    while waited < timeout_s:
        try:
            val = await _js(page, "document.querySelectorAll('.ProductCard').length")
            try:
                cards = int(val)
            except (TypeError, ValueError):
                cards = 0
        except Exception:  # noqa: BLE001 — a failed probe just means "not yet"
            cards = 0
        if cards > 0:
            if label:
                print(f"  [{label}] Cards rendered: {cards} (after {waited:.0f}s)")
            return cards
        await asyncio.sleep(3.0)
        waited += 3.0
    if label:
        print(f"  [{label}] No .ProductCard after {timeout_s:.0f}s — page did not render")
    return cards


async def scrape_red_prices_async():
    print("🔄 [RED] Starting...")
    browser = None
    proc = None
    tmp_profile = None
    products = []
    scrape_success = False

    # v1.20 PERF-07: scrapers share the VLESS bridge with cart-add; lazy
    # import so module is importable even when bridge_semaphore isn't.
    from cart.bridge_semaphore import scraper_slot

    try:
        browser, proc, tmp_profile = await _launch_browser()

        page = await browser.get('https://vkusvill.ru')
        await asyncio.sleep(3)

        await _load_cookies(page)

        page = await browser.get(RED_URL)
        await _wait_for_cards(page, label="RED")

        # Check if logged in
        page_text = await _js(page, 'document.body.innerText')
        is_logged_in = "Войти" not in str(page_text) and ("Кабинет" in str(page_text) or "Выход" in str(page_text))
        if not is_logged_in:
            print("⚠️ [RED] Not logged in! Results may be for wrong location.")

        is_active = await _js(page, """
            (() => {
                return document.querySelectorAll('.ProductCard').length > 0;
            })()
        """)
        print(f"  [RED] Products visible: {is_active}")

        # v1.20 PERF-07: wrap the pagination detail-fetch batch — each
        # "Показать ещё" click triggers a backend fetch over the shared bridge.
        async with scraper_slot("scrape_red"):
         # Smart pagination: scroll + click "Показать ещё" until no new in-stock products
         prev_in_stock = 0
         no_increase_count = 0

         for batch in range(20):
            await _js(page, """
                (() => {
                    const btn = Array.from(document.querySelectorAll('button, a')).find(
                        b => b.innerText.toLowerCase().includes('\u043f\u043e\u043a\u0430\u0437\u0430\u0442\u044c \u0435\u0449') && b.offsetParent
                    );
                    if (btn) btn.click();
                })()
            """)
            await asyncio.sleep(2)

            await _js(page, 'window.scrollBy(0, 500)')
            await asyncio.sleep(1)

            total_count = await _js(page, "document.querySelectorAll('.ProductCard').length")
            in_stock_count = await _js(page, """
                (() => {
                    let count = 0;
                    document.querySelectorAll('.ProductCard').forEach(card => {
                        const text = card.innerText;
                        if (text.includes('\u0412 \u043d\u0430\u043b\u0438\u0447\u0438\u0438') && !text.includes('\u041d\u0435 \u043e\u0441\u0442\u0430\u043b\u043e\u0441\u044c')) count++;
                    });
                    return count;
                })()
            """)

            print(f"  [RED] Total: {total_count}, In-stock: {in_stock_count}")

            if (in_stock_count or 0) <= prev_in_stock:
                no_increase_count += 1
                if no_increase_count >= 2:
                    print("  [RED] No new in-stock products - done")
                    break
            else:
                no_increase_count = 0

            prev_in_stock = in_stock_count or 0

        raw_products = await _js(page, r"""
            (() => {
                const products = [];
                document.querySelectorAll('.ProductCard').forEach(card => {
                    const cardText = card.innerText;
                    if (cardText.includes('\u041d\u0435 \u043e\u0441\u0442\u0430\u043b\u043e\u0441\u044c')) return;
                    if (!cardText.includes('\u0412 \u043d\u0430\u043b\u0438\u0447\u0438\u0438')) return;

                    const titleEl = card.querySelector('.ProductCard__link');
                    const priceEl = card.querySelector('.js-datalayer-catalog-list-price');
                    const oldPriceEl = card.querySelector('.js-datalayer-catalog-list-price-old');
                    const imgEl = card.querySelector('.ProductCard__imageLink img') || card.querySelector('img');
                    const catEl = card.querySelector('.js-datalayer-catalog-list-category');

                    if (titleEl) {
                        const url = titleEl.href || '';
                        // v1.27 hotfix 2026-05-23: VkusVill URLs are
                        // /goods/slug-{ID}/ — never had .html suffix.
                        // Falls back to the legacy .html match in case
                        // any historical URL ever did use it.
                        const idMatch = url.match(/-(\d+)\/?$/) || url.match(/(\d+)\.html/);
                        let imgSrc = '';
                        if (imgEl) imgSrc = imgEl.getAttribute('data-src') || imgEl.src || '';
                        if (!imgSrc || imgSrc.includes('data:image')) {
                            const source = card.querySelector('picture source[srcset]');
                            if (source && source.srcset) imgSrc = source.srcset.split(' ')[0];
                        }
                        if (!imgSrc || imgSrc.includes('data:image')) {
                            const bgEl = card.querySelector('.ProductCard__imageLink, .ProductCard__image');
                            if (bgEl) {
                                const bg = window.getComputedStyle(bgEl).backgroundImage;
                                if (bg && bg !== 'none' && bg.startsWith('url'))
                                    imgSrc = bg.replace(/^url\(['"]?/, '').replace(/['"]?\)$/, '');
                            }
                        }
                        if (imgSrc && (imgSrc.includes('no-image.svg') || imgSrc.includes('data:image') || imgSrc.includes('spacer.gif')))
                            imgSrc = '';

                        products.push({
                            id: idMatch ? idMatch[1] : '',
                            name: titleEl.innerText.trim(),
                            url: url,
                            currentPrice: priceEl ? priceEl.innerText.trim() : '0',
                            oldPrice: oldPriceEl ? oldPriceEl.innerText.trim() : '0',
                            image: imgSrc,
                            stockText: cardText,
                            unit: '\u0448\u0442',
                            rawCategory: catEl ? catEl.innerText.trim() : '',
                            type: 'red'
                        });
                    }
                });
                return products;
            })()
        """)
        observed_monotonic_ns = time.monotonic_ns()
        observed_at = time.time()
        # Earliest product-specific DOM result, before normalization/save.
        # Only local validated observations; never trigger network/Telegram here.
        if is_logged_in and is_active and isinstance(raw_products, list):
            try:
                from backend.collector_observation import observe_dom_batch
                from utils import load_category_db
                from config import DATABASE_PATH
                observe_dom_batch(raw_products, 'red', observed_monotonic_ns,
                                  trusted=True, observed_at=observed_at, db_path=DATABASE_PATH,
                                  parse_stock=parse_stock, category_db=load_category_db())
            except Exception as exc:
                print('[FAVORITE_OUTBOX] Observation failed:', type(exc).__name__)
        raw_products = raw_products or []

        for p in raw_products:
            if not isinstance(p, dict):
                continue
            p['currentPrice'] = clean_price(p.get('currentPrice', '0'))
            p['oldPrice'] = clean_price(p.get('oldPrice', '0'))
            p = synthesize_discount(p)
            p['stock'] = parse_stock(p.get('stockText', ''))
            p['unit'] = normalize_stock_unit(p.get('unit'), p['stock'])
            if 'stockText' in p:
                del p['stockText']
            raw_cat = p.get('rawCategory', '').split('//')[0].strip()
            p['category'] = normalize_category(raw_cat, p.get('name', ''), p.get('id'))
            if 'rawCategory' in p:
                del p['rawCategory']
            products.append(p)

        products = deduplicate_products(products)
        print(f"✅ [RED] Found {len(products)} products")
        # Guard: login failure + 0 products = don't overwrite old data
        if not is_logged_in and len(products) == 0:
            print("⚠️ [RED] Login failed and 0 products — preserving previous data.")
            scrape_success = False
        else:
            scrape_success = True

    except Exception as e:
        print(f"❌ [RED] Error: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if browser:
            try:
                browser.stop()
            except Exception:
                pass
        if proc:
            try:
                proc.kill()
            except Exception:
                pass
        if tmp_profile and os.path.isdir(tmp_profile):
            try:
                shutil.rmtree(tmp_profile, ignore_errors=True)
            except Exception:
                pass

        output_path = os.path.join(DATA_DIR, "red_products.json")
        save_products_safe(products, output_path, success=scrape_success)

    return products


def scrape_red_prices():
    if not check_vkusvill_available():
        return []
    try:
        return asyncio.run(scrape_red_prices_async())
    except Exception as exc:  # noqa: BLE001 — only the CDP drop is retried
        if not _is_ws_drop(exc):
            raise
        print(f"  [RED] CDP connection dropped ({type(exc).__name__}: {exc}) "
              f"— retrying once with a fresh browser")
        return asyncio.run(scrape_red_prices_async())
def _is_ws_drop(exc: BaseException) -> bool:
    """True when the CDP websocket died mid-run (RED/YELLOW lost whole cycles to this).

    Seen in production on 20.11.2026: ``websockets.exceptions.ConnectionClosedError:
    no close frame received or sent`` raised out of ``page.evaluate`` — the browser was
    gone, not the session, but the uncaught exception exited the scraper with code 1 and
    the cycle was recorded as failed. GREEN already recovers from this via
    ``_reacquire_page``; RED and YELLOW had no such handling.
    """
    name = type(exc).__name__
    text = str(exc).lower()
    if "ConnectionClosed" in name or "ConnectionClosed" in type(exc).__mro__[0].__name__:
        return True
    markers = ("connectionclosed", "no close frame", "websocket", "target closed",
               "browser has disconnected", "connection reset")
    return any(m in text for m in markers)


if __name__ == "__main__":
    result = scrape_red_prices()
    # BUG-2 fix: exit 1 on failure so scheduler detects it
    if not result:
        sys.exit(1)
