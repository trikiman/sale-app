"""
FastAPI Backend for VkusVill Mini App
Serves product data, handles favorites, and provides admin panel
"""
# CRITICAL: Set ProactorEventLoop BEFORE any async code.
# uvicorn --reload spawns child processes that need this policy to
# spawn Chrome subprocess via nodriver. Must be in main.py, NOT just run.py.
import sys as _sys
if _sys.platform == 'win32':
    import asyncio as _asyncio
    _asyncio.set_event_loop_policy(_asyncio.WindowsProactorEventLoopPolicy())

# CRITICAL FIX: Monkey-patch nodriver's Cookie.from_json() to handle Chrome removing
# the 'sameParty' field from CDP responses. Without this, browser.cookies.get_all()
# hangs forever because nodriver's internal KeyError is swallowed by its event listener.
try:
    import nodriver.cdp.network as _cdn
    _original_cookie_from_json = _cdn.Cookie.from_json

    @classmethod
    def _patched_cookie_from_json(cls, json_data):
        if 'sameParty' not in json_data:
            json_data['sameParty'] = False
        return _original_cookie_from_json.__func__(cls, json_data)

    _cdn.Cookie.from_json = _patched_cookie_from_json
except Exception:
    pass  # nodriver not installed or different version
from fastapi import FastAPI, HTTPException, BackgroundTasks, Header, Query, Body, Request, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# v1.30 GREEN-UP-02: run-lock zombie policy (dependency-free module, see backend/run_guard.py)
try:
    from backend.run_guard import is_zombie_run
except ImportError:  # `uvicorn main:app` — backend/ itself on sys.path
    from run_guard import is_zombie_run
from typing import Any, Dict, List, Optional
import hashlib
import hmac
import time as _time
from collections import deque
from datetime import datetime
import json
import math
import os
import secrets
import sys
import uuid

# Windows: asyncio.create_subprocess_exec() requires ProactorEventLoop.
# uvicorn --reload forces SelectorEventLoop which can't spawn subprocesses.
if sys.platform == 'win32':
    import asyncio as _asyncio
    _asyncio.set_event_loop_policy(_asyncio.WindowsProactorEventLoopPolicy())
    # BUG-027: Fix UnicodeEncodeError on Windows console
    try:
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    except (AttributeError, Exception):
        pass

import subprocess
import threading
import logging

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.db import Database
# PlaywrightScraper removed — migrated to nodriver
from cart.vkusvill_api import VkusVillCart
from bot.auth import get_user_cookies_path
from keepalive.warmup import NUDGE_QUEUE, hash_user_id

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(os.path.dirname(__file__), "backend_test.log"), encoding='utf-8')
    ]
)
logger = logging.getLogger(__name__)

# Load admin token from config / env
# Load admin token from config / env
try:
    from config import ADMIN_TOKEN
except Exception:
    ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
if not ADMIN_TOKEN:
    logger.warning("ADMIN_TOKEN not set! Admin endpoints will reject all requests.")

# Load Telegram bot token for initData HMAC validation (BUG-038/039)
try:
    from config import TELEGRAM_TOKEN
except Exception:
    TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
if not TELEGRAM_TOKEN:
    logger.warning("TELEGRAM_TOKEN not set! Telegram initData validation will be disabled.")

app = FastAPI(title="VkusVill Mini App API", version="1.0.0")

# CORS for mini app
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:8000",
        "https://web.telegram.org",
        "https://vkusvill-proxy.vercel.app",
        "https://vkusvillsale.vercel.app",
        os.environ.get("WEB_APP_ORIGIN", "https://t.me"),
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["Content-Type", "X-Admin-Token", "Authorization"],
)

# GZip compression for API responses (PERF-08)
app.add_middleware(GZipMiddleware, minimum_size=500)

# Initialize database
db = Database()

# Data paths
BASE_PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_PROJECT_DIR, "data")
PROPOSALS_PATH = os.path.join(DATA_DIR, "proposals.json")
MINIAPP_DIST = os.path.join(BASE_PROJECT_DIR, "miniapp", "dist")
TECH_PROFILE_DIR = os.path.join(DATA_DIR, "tech_profile")
# v1.20 Phase 66 OBS-05: cart-add event ledger
_CART_EVENTS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "cart_events.jsonl")
_CART_EVENT_WARMUP_FRESHNESS_S = 300.0
_CART_EVENT_CONCURRENT_RECALC_WINDOW_S = 12.0
VKUSVILL_BACKOFF_SECONDS = 60
_vkusvill_backoff_until = 0.0

# Phase 74 (v1.23 PERF-10): product_details cold-path fetch through the xray
# bridge. The pre-v1.15 two-phase probe (HEAD at 4s × N proxies, then fetch)
# is dead weight now — xray `observatory`+`leastPing` picks the fastest live
# outbound per connection, v1.19 pre-flight probe catches broken bridges, and
# v1.21 reprobe daemon keeps the admitted pool alive. Healthy bridge latency
# is 30-40ms loopback; 1s connect leaves 25-33x margin, 3s read leaves
# 2.5-10x margin on the VkusVill TTFB.
_DETAIL_BRIDGE_PROXY = "socks5://127.0.0.1:10808"
_DETAIL_MAX_RETRIES = 3

# Singleton ProxyManager for all VkusVill connections (v1.4 PROXY-01)
import sys as _sys
if BASE_PROJECT_DIR not in _sys.path:
    _sys.path.insert(0, BASE_PROJECT_DIR)
from backend.favorite_outbox_worker import install as _install_favorite_outbox
_install_favorite_outbox(app, db.db_path)
from proxy_manager import ProxyManager
_proxy_manager = ProxyManager(log_func=lambda msg: logger.info(f"[PROXY] {msg}"))

# Mount assets directory if it exists
assets_dir = os.path.join(MINIAPP_DIST, "assets")
if os.path.exists(assets_dir):
    app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

# ─── Scraper State ────────────────────────────────────────────────────────────

scraper_status: dict = {
    "green":      {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "red":        {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "yellow":     {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "merge":      {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "login":      {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "categories": {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
    "catalog_discovery": {"running": False, "last_run": None, "exit_code": None, "last_output": ""},
}

log_buffer: deque = deque(maxlen=1000)
_scraper_processes: dict = {}

# Per-name locks — prevent two simultaneous requests launching the same scraper twice
_run_locks: dict = {
    name: threading.Lock()
    for name in ["green", "red", "yellow", "merge", "login", "categories", "catalog_discovery"]
}
_phone_map_lock = threading.Lock()  # R2-9: File lock for user_phone_map.json

# v1.30 GREEN-UP-02: a run can outlive its useful life. The worker thread blocks
# on `for line in proc.stdout` while the child is alive but silent (typical when
# Chrome died and the scraper sits in a socket read), so its `finally` never runs
# and `scraper_status[name]["running"]` stays True forever. Every later tick then
# logs "Already running, skipping" and the colour ages out — this is what left
# green_products.json untouched for 42 minutes on 2026-11-15.
_RUN_STALE_SECONDS = int(os.environ.get("SALEAPP_RUN_STALE_SECONDS", "900"))
_run_started_at: dict = {}
_GREEN_UPTIME_PATH = os.path.join(DATA_DIR, "green_uptime.jsonl")


def _uptime_record_outcome(name: str, *, ok: bool, exit_code: int | None, duration_s: float | None) -> None:
    """v1.30 GREEN-UP-03: one JSONL line per green cycle, for the 168 h proof.

    Reads the live snapshot right after the worker finished so `live_count` and
    `empty_reason` describe what that cycle actually produced. Best effort —
    a recorder failure must never fail the scrape.
    """
    if name != "green":
        return
    live_count, empty_reason = None, None
    try:
        gp = os.path.join(DATA_DIR, "green_products.json")
        if os.path.exists(gp):
            with open(gp, "r", encoding="utf-8") as f:
                gd = json.load(f)
            live_count = int(gd.get("live_count") or 0)
            empty_reason = gd.get("empty_reason")
    except Exception:
        pass
    _uptime_record_cycle(
        _GREEN_UPTIME_PATH,
        ts=_time.time(), ok=ok, exit_code=exit_code,
        live_count=live_count, empty_reason=empty_reason,
        duration_s=duration_s,
    )


def _kill_quietly(proc) -> None:
    """Terminate a child process, ignoring races and already-dead states."""
    try:
        if proc is not None and proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _run_flag_is_zombie(name: str) -> bool:
    """True when ``running`` is set but the run has outlived _RUN_STALE_SECONDS."""
    return is_zombie_run(_run_started_at.get(name), _time.time(), _RUN_STALE_SECONDS)
CATALOG_DISCOVERY_SCRIPT = os.path.join(BASE_PROJECT_DIR, "scrape_catalog_discovery.py")
CATALOG_DISCOVERY_STATE_PATH = os.path.join(DATA_DIR, "catalog_discovery_state.json")

# Per-user login sessions: {user_id: {"driver": uc.Chrome, "created_at": float}}
_login_sessions: dict = {}
_LOGIN_TTL_SECONDS = 600  # 10 minutes max for login flow

# Async login jobs: {job_id: {status, message, result, user_id, created_at}}
_login_jobs: dict = {}
_LOGIN_JOB_TTL = 600  # 10 minutes

# Async verify jobs: {job_id: {status, message, result, user_id, created_at}}
_verify_jobs: dict = {}
_VERIFY_JOB_TTL = 300  # 5 minutes

# R2-3: In-memory login rate limiter: {phone_10: [timestamps]}
_login_attempts: dict = {}
_LOGIN_RATE_LIMIT = 3  # max attempts per phone
_LOGIN_RATE_WINDOW = 600  # within 10 minutes


def _run_script(name: str, script_path: str):
    """Run a Python script in a background thread, capturing output.
    Uses a per-name lock so the check+set of 'running' is atomic.
    """
    lock = _run_locks.get(name)
    if lock is None:
        logger.warning(f"No lock registered for scraper '{name}', skipping")
        return
    with lock:
        if scraper_status[name]["running"]:
            if not _run_flag_is_zombie(name):
                log_buffer.append(f"[{name}] Already running, skipping.")
                return
            # Zombie run: the process is gone or unresponsive but the flag never
            # cleared. Kill the leftover, clear the flag and start fresh instead
            # of letting the whole colour age out.
            age = int(_time.time() - _run_started_at.get(name, _time.time()))
            _kill_quietly(_scraper_processes.get(name))
            _scraper_processes.pop(name, None)
            scraper_status[name]["running"] = False
            log_buffer.append(
                f"[{name}] Zombie run detected ({age}s > {_RUN_STALE_SECONDS}s) "
                f"— killed and restarting"
            )
        # Atomic: mark running while still holding the lock
        scraper_status[name]["running"] = True
        _run_started_at[name] = _time.time()
        scraper_status[name]["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        scraper_status[name]["last_output"] = ""

    lines: list = []  # capped at 5000 lines to prevent memory issues

    def worker():
        _watchdog = None
        proc = None  # bound even if Popen itself raises, the finally reads it
        try:
            proc = subprocess.Popen(
                [sys.executable, script_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=BASE_PROJECT_DIR,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONPATH": BASE_PROJECT_DIR},  # R2-17
            )
            _scraper_processes[name] = proc
            # v1.30 GREEN-UP-02: hard ceiling. Without it a silent-but-alive
            # child pins this thread in `for line in proc.stdout` forever and the
            # running flag never clears (see _RUN_STALE_SECONDS above).
            _watchdog = threading.Timer(_RUN_STALE_SECONDS, _kill_quietly, args=(proc,))
            _watchdog.daemon = True
            _watchdog.start()
            for line in proc.stdout:
                line = line.rstrip()
                lines.append(line)
                log_buffer.append(f"[{name}] {line}")
            proc.wait()
            _watchdog.cancel()
            scraper_status[name]["exit_code"] = proc.returncode
            status_emoji = "OK" if proc.returncode == 0 else "ERR"
            log_buffer.append(f"[{name}] {status_emoji} Finished (exit {proc.returncode})")
        except Exception as exc:
            log_buffer.append(f"[{name}] Exception: {exc}")
            scraper_status[name]["exit_code"] = -1
        finally:
            if _watchdog is not None:
                try:
                    _watchdog.cancel()
                except Exception:
                    pass
            # NOTE: uptime is recorded by scrape_green.py itself, not here.
            # The scheduler runs that script as a plain subprocess every ~60 s,
            # so recording in this worker measured only manual API runs and left
            # the soak window at `cycles: 1` while the real loop kept running.
            # Recording in both places would double-count every manual run.
            scraper_status[name]["running"] = False
            _run_started_at.pop(name, None)
            scraper_status[name]["last_output"] = "\n".join(lines[-40:])
            _scraper_processes.pop(name, None)
            # Cap lines to prevent unbounded memory growth
            if len(lines) > 5000:
                lines[:] = lines[-1000:]

    threading.Thread(target=worker, daemon=True).start()


def _copy_tech_profile(src_dir: str, dst_dir: str = TECH_PROFILE_DIR):
    if not src_dir or not os.path.isdir(src_dir):
        return False

    import shutil

    if os.path.exists(dst_dir):
        shutil.rmtree(dst_dir, ignore_errors=True)
    shutil.copytree(src_dir, dst_dir)
    return True


def _load_catalog_discovery_state() -> dict:
    if not os.path.exists(CATALOG_DISCOVERY_STATE_PATH):
        return {"updated_at": None, "sources": {}}
    try:
        with open(CATALOG_DISCOVERY_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data.setdefault("updated_at", None)
            data.setdefault("sources", {})
            return data
    except Exception as exc:
        return {
            "updated_at": None,
            "sources": {},
            "error": f"failed to load discovery state: {exc}",
        }
    return {"updated_at": None, "sources": {}}


def _cleanup_debug_screenshots():
    """R2-4: Remove login debug screenshots older than 1 hour."""
    try:
        max_age = 3600  # 1 hour
        now = _time.time()
        for fname in os.listdir(DATA_DIR):
            if fname.startswith("login_") and fname.endswith(".png"):
                fpath = os.path.join(DATA_DIR, fname)
                if now - os.path.getmtime(fpath) > max_age:
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
    except Exception:
        pass


def _cleanup_temp_profile_dirs():
    """R2-5: Remove orphaned Chrome temp profile directories."""
    import tempfile
    import shutil
    try:
        tmp_dir = tempfile.gettempdir()
        now = _time.time()
        for entry in os.listdir(tmp_dir):
            if entry.startswith("uc_"):
                full = os.path.join(tmp_dir, entry)
                if os.path.isdir(full) and now - os.path.getmtime(full) > 3600:
                    try:
                        shutil.rmtree(full, ignore_errors=True)
                    except Exception:
                        pass
    except Exception:
        pass


def _periodic_cleanup():
    """R2-23/44: Background timer to clean stale login sessions and temp files."""
    while True:
        _time.sleep(300)  # Every 5 minutes
        _evict_stale_login_sessions()
        _cleanup_debug_screenshots()
        _cleanup_temp_profile_dirs()

# Start periodic cleanup on import
threading.Thread(target=_periodic_cleanup, daemon=True).start()

def _require_token(token: Optional[str]):
    if not ADMIN_TOKEN or not token or not hmac.compare_digest(token, ADMIN_TOKEN):
        logger.warning("Admin auth failed: token mismatch")
        raise HTTPException(status_code=403, detail="Invalid admin token")


def validate_telegram_init_data(init_data: str, bot_token: str) -> dict | None:
    """Validate Telegram MiniApp initData using HMAC-SHA256.
    Returns parsed user dict if valid, None if invalid.
    See: https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    from urllib.parse import parse_qsl
    try:
        params = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = params.pop('hash', '')
        if not received_hash:
            return None

        # Check auth_date freshness (reject if > 5 min old)
        auth_date = int(params.get('auth_date', '0'))
        if abs(_time.time() - auth_date) > 300:
            return None

        # Sort and create data_check_string
        sorted_params = sorted(params.items())
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted_params)

        # HMAC chain: WebAppData -> bot_token -> data_check_string
        secret_key = hmac.new(
            key=b"WebAppData",
            msg=bot_token.encode(),
            digestmod=hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            key=secret_key,
            msg=data_check_string.encode(),
            digestmod=hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        # Parse user JSON from params
        user_json = params.get('user', '{}')
        user = json.loads(user_json)
        return user
    except Exception:
        return None


def _validate_user_header(request: Request, expected_user_id: str):
    """BUG-038/039: IDOR protection with dual auth paths.

    Path 1 (Telegram MiniApp): Validate initData HMAC signature.
    Path 2 (Guest/Browser): Fall back to X-Telegram-User-Id header match.

    Either path must confirm the request is from the claimed user.
    """
    # Path 1: Try Telegram initData (cryptographic proof)
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("tma "):
        init_data = auth_header[4:]  # Strip "tma " prefix
        if not TELEGRAM_TOKEN:
            logger.warning("initData received but TELEGRAM_TOKEN not configured")
            raise HTTPException(status_code=500, detail="Server auth not configured")
        user = validate_telegram_init_data(init_data, TELEGRAM_TOKEN)
        if user and str(user.get("id", "")) == str(expected_user_id):
            return True  # Valid Telegram user, authorized
        # initData provided but invalid or user mismatch
        raise HTTPException(status_code=403, detail="Invalid Telegram authorization")

    # Path 2: Fallback to header check (guest/browser users)
    header_uid = request.headers.get("x-telegram-user-id", "")
    if not header_uid or str(header_uid) != str(expected_user_id):
        raise HTTPException(status_code=403, detail="User ID mismatch")

    return False  # Header-only compatibility is not push authority

def _favorite_push_allowed(user_id: str, verified: bool) -> bool:
    """Fail closed: only a verified recipient and trusted runtime policy."""
    if verified is not True or not user_id.isascii() or not user_id.isdigit() or int(user_id) <= 0:
        return False
    try:
        policy = getattr(app.state, 'favorite_push_policy', None)
        return callable(policy) and policy(int(user_id)) is True
    except Exception:
        return False


# ─── Pydantic Models ──────────────────────────────────────────────────────────

class Product(BaseModel):
    id: str
    name: str
    url: str
    currentPrice: str
    oldPrice: str
    image: str
    stock: float
    unit: str
    category: str
    type: str  # green, red, yellow
    group: Optional[str] = None
    subgroup: Optional[str] = None
    # v1.27: True when this product appeared in the latest scrape but
    # not in the immediately-prior one. Frontend renders a golden badge.
    # Stays True only until the next merge cycle, after which the same
    # product becomes "known" again. Defaults to False so older
    # proposals.json files (no isNew field) deserialize cleanly.
    isNew: Optional[bool] = False


class ProductsResponse(BaseModel):
    updatedAt: str
    greenLiveCount: Optional[int] = 0
    # v1.30 (2026-11-18): greenLiveCount is read from proposals.json (stamped at
    # merge time) while the cards come from that same payload. When a green scrape
    # lands between merge and request the two disagree — the counter says "4
    # зелёных" over a list holding 1 card. Observed live at 04:55 MSK. Expose both
    # numbers so the drift is visible in the contract instead of in a screenshot.
    greenListedCount: Optional[int] = None
    greenCountMismatch: Optional[int] = None
    greenMissing: Optional[bool] = False
    # 2026-08-13: why the green list is empty, when it is. One of
    # "source_empty" (VkusVill shows no green items), "unknown_empty"
    # (empty without that banner — markup drift / seed failure / auth),
    # "missing" (no snapshot), or None when green has items.
    greenEmptyReason: Optional[str] = None
    dataStale: Optional[bool] = False
    staleInfo: Optional[List[str]] = None
    sourceFreshness: Optional[Dict[str, Any]] = None
    cycleState: Optional[Dict[str, Any]] = None
    # v1.24 UX-STALE-01: all-3-sources-stale signal. Present only when
    # green+red+yellow are ALL stale (pool-outage scenario). Client
    # renders a prominent banner + per-card stale badges instead of
    # empty grid.
    staleAll: Optional[Dict[str, Any]] = None
    # v1.26 Phase 85 UX-EMPTY-01: distinguishes fresh-deploy "scrapers
    # haven't run yet" from "scrapers ran but VkusVill has no sales"
    # from "all sources stale, scrapers degraded". Frontend renders
    # differentiated copy. One of:
    #   "fresh_deploy"     — no source files exist yet (just deployed)
    #   "all_stale"        — all source files exist but every isStale=true
    #   "genuinely_empty"  — files fresh, scrapes succeeded, no active sales
    # Only set when products list is empty; null otherwise.
    emptyReason: Optional[str] = None
    products: List[Product]


class FavoriteRequest(BaseModel):
    product_id: str
    product_name: str

    is_favorite: Optional[bool] = None


class FavoriteResponse(BaseModel):
    product_id: str
    product_name: str
    is_favorite: bool

class CartAddRequest(BaseModel):
    user_id: str
    product_id: int
    is_green: int = 0
    price_type: int = 1
    allow_pending: bool = False
    client_request_id: Optional[str] = None


# ─── Public Endpoints ─────────────────────────────────────────────────────────

@app.get("/")
def root():
    index_path = os.path.join(MINIAPP_DIST, "index.html")
    if os.path.exists(index_path):
        return FileResponse(
            index_path,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            }
        )
    return {"status": "ok", "message": "VkusVill Mini App API (Frontend not built yet)"}

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    vite_svg = os.path.join(MINIAPP_DIST, "vite.svg")
    if os.path.exists(vite_svg):
        return FileResponse(vite_svg)
    return HTMLResponse(status_code=404)


def _load_product_record(product_id: str) -> Optional[dict]:
    proposals_path = os.path.join(DATA_DIR, "proposals.json")
    try:
        with open(proposals_path, encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return None

    for product in data.get('products', []):
        if str(product.get('id')) == str(product_id):
            return product
    return None


def _fallback_product_details(product_id: str, product: Optional[dict], reason: str = "") -> dict:
    image = ""
    weight = ""
    if product:
        image = str(product.get("image") or "").strip()
        weight = str(product.get("weight") or "").strip()

    images = [image] if image else []
    return {
        "id": product_id,
        "weight": weight,
        "description": "",
        "shelf_life": "",
        "storage": "",
        "composition": "",
        "nutrition": "",
        "images": images,
        "source_unavailable": True,
        "source_error": reason,
    }


def _fallback_cart_items(reason: str = "") -> dict:
    return {
        "items_count": 0,
        "total_price": 0,
        "items": [],
        "source_unavailable": True,
        "source_error": reason,
    }


def _mark_vkusvill_backoff():
    global _vkusvill_backoff_until
    _vkusvill_backoff_until = _time.time() + VKUSVILL_BACKOFF_SECONDS


def _vkusvill_backoff_active() -> bool:
    return _time.time() < _vkusvill_backoff_until

@app.get("/api/product/{product_id}/details")
async def product_details(product_id: str):
    """Fetch full product details from VkusVill product page (on-demand)."""
    import re
    from backend import detail_service, detail_events

    _detail_start = _time.time()

    product = _load_product_record(product_id)
    url = product.get('url', '') if product else ''

    if not url:
        raise HTTPException(status_code=404, detail="Product not found")

    # Check cache first — instant return
    cached = detail_service.read_cache(product_id)
    if cached:
        detail_events.append_event(
            product_id=product_id,
            duration_ms=int((_time.time() - _detail_start) * 1000),
            cached=True,
            retry_count=0,
            outcome="cached",
        )
        return cached

    # Fetch HTML via xray bridge — no per-proxy HEAD probe needed.
    # v1.23 PERF-10: the pre-v1.15 two-phase loop was a SOCKS5-era artifact;
    # post-v1.15 the whole pool is collapsed behind a single xray inbound at
    # 127.0.0.1:10808 with `observatory`+`leastPing` picking the fastest
    # live outbound per connection (v1.17). v1.19 pre-flight probe + v1.21
    # reprobe daemon already guard the bridge — a 4s HEAD probe before every
    # cache-miss was 4-12s of dead weight in front of a 1-3s fetch.
    html = None
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"

    import httpx

    retry_count = 0
    last_error: Optional[str] = None
    for attempt in range(_DETAIL_MAX_RETRIES):
        retry_count = attempt + 1
        try:
            # Timeouts tuned to a healthy VLESS bridge profile:
            # connect 1s (loopback + xray dial), read 3s (VkusVill TTFB
            # healthy is 0.3-1.2s so 2.5-10x margin), write/pool 1s.
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=1.0, read=3.0, write=1.0, pool=1.0),
                follow_redirects=True,
                proxy=_DETAIL_BRIDGE_PROXY,
            ) as client:
                resp = await client.get(url, headers={
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml",
                })
            if resp.status_code == 200 and len(resp.text) > 500:
                html = resp.text
                logger.info(
                    f"[DETAIL-FETCH] Product {product_id}: {len(html)}b via bridge "
                    f"on attempt {retry_count} in {resp.elapsed.total_seconds():.2f}s"
                )
                break
            last_error = f"status_{resp.status_code}"
            logger.warning(
                f"[DETAIL-FETCH] Product {product_id}: bridge returned status "
                f"{resp.status_code} on attempt {retry_count}"
            )
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            last_error = type(e).__name__
            logger.warning(
                f"[DETAIL-FETCH] Product {product_id}: bridge {type(e).__name__} "
                f"on attempt {retry_count}"
            )
        except Exception as e:  # noqa: BLE001 - retry all transient fetch errors
            last_error = type(e).__name__
            logger.warning(
                f"[DETAIL-FETCH] Product {product_id}: bridge error "
                f"on attempt {retry_count}: {e}"
            )

    if not html:
        logger.info(
            f"[DETAIL-FETCH] Product {product_id}: all {retry_count} attempts failed ({last_error})"
        )
        detail_events.append_event(
            product_id=product_id,
            duration_ms=int((_time.time() - _detail_start) * 1000),
            cached=False,
            retry_count=retry_count,
            outcome="failed",
        )
        return _fallback_product_details(product_id, product, last_error or "Bridge fetch failed")

    if len(html) < 500:
        detail_events.append_event(
            product_id=product_id,
            duration_ms=int((_time.time() - _detail_start) * 1000),
            cached=False,
            retry_count=retry_count,
            outcome="fallback",
        )
        return _fallback_product_details(product_id, product, "Empty HTML response")

    def strip_tags(s):
        return re.sub(r'<[^>]+>', ' ', s or '').replace('&nbsp;', ' ').replace('&amp;', '&').strip()
    def clean(s):
        return re.sub(r'\s+', ' ', strip_tags(s)).strip()

    # Weight
    m = re.search(r'ProductCard__weight[^>]*>([^<]+)', html)
    weight = m.group(1).strip() if m else ''

    # Description
    m = re.search(r'VV23_DetailProdPageInfoDescItem__Desc[^>]*>([\s\S]{10,2000}?)</div>', html)
    description = clean(m.group(1)) if m else ''

    # Shelf life
    m = re.search(r'Годен\s*</[^>]+>\s*<[^>]+>([^<]+)', html)
    shelf_life = m.group(1).strip() if m else ''

    # Storage
    m = re.search(r'Условия хранения\s*</[^>]+>\s*<[^>]+>([^<]{5,150})', html)
    storage = clean(m.group(1)) if m else ''

    # Accordion sections (Состав, Питание и энергетическая ценность, etc.)
    sections = {}
    for title, body in re.findall(
        r'Accordion__Title[^>]*>([\s\S]{1,120}?)</[a-z]+>[\s\S]{0,400}?Accordion__BodyInner[^>]*>([\s\S]{10,1500}?)</div>\s*</div>\s*</div>\s*</div>',
        html
    ):
        t = clean(title)
        b = clean(body)
        if t and b:
            sections[t] = b

    composition = sections.get('Состав', '')
    nutrition = sections.get('Пищевая и энергетическая ценность', '') or sections.get('Питание', '')

    # Full-size gallery images — extract unique images from HTML, keep EXACT URLs
    # Do NOT construct URLs (e.g. force site_BigWebP) because many UUIDs don't exist
    # in that format (confirmed: 2/3 tested UUIDs return 404 on site_BigWebP)
    all_img_urls = re.findall(
        r'https://img\.vkusvill\.ru/pim/images/[^\s"\'?]+',
        html
    )
    seen_uuids = set()
    imgs = []
    for img_url in all_img_urls:
        m = re.search(r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.\w+)', img_url)
        if not m:
            continue
        uuid_file = m.group(1)
        uuid_part = uuid_file.split('.')[0]
        if uuid_part in seen_uuids:
            continue
        seen_uuids.add(uuid_part)
        # Keep the original URL as-is (strip query params only)
        clean_url = img_url.split('?')[0]
        imgs.append(clean_url)

    result = {
        "id": product_id,
        "weight": weight,
        "description": description,
        "shelf_life": shelf_life,
        "storage": storage,
        "composition": composition,
        "nutrition": nutrition,
        "images": imgs,
    }

    # Cache for next time
    detail_service.write_cache(product_id, result)

    detail_events.append_event(
        product_id=product_id,
        duration_ms=int((_time.time() - _detail_start) * 1000),
        cached=False,
        retry_count=retry_count,
        outcome="ok",
    )

    return result


# In-memory image cache: {url: (content_bytes, content_type, timestamp)}
_img_cache: dict = {}
_IMG_CACHE_MAX = 200
_IMG_CACHE_TTL = 3600  # 1 hour


@app.get("/api/img")
async def proxy_image(url: str = ""):
    """Proxy VkusVill images with in-memory caching."""
    import httpx
    from urllib.parse import urlparse
    if not url:
        raise HTTPException(status_code=400, detail="Missing url parameter")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith("vkusvill.ru"):
        raise HTTPException(status_code=400, detail="Invalid image URL")
    # Check in-memory cache
    now = _time.time()
    cached = _img_cache.get(url)
    if cached and (now - cached[2]) < _IMG_CACHE_TTL:
        return Response(
            content=cached[0],
            media_type=cached[1],
            headers={"Cache-Control": "public, max-age=86400", "X-Cache": "HIT"},
        )
    try:
        _headers = {
            "Referer": "https://vkusvill.ru/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        content = None
        ct = "image/webp"

        # Smart routing: CDN domains work direct from EC2, non-CDN need proxy
        is_cdn = "cdn" in parsed.hostname
        
        if is_cdn:
            # CDN images (cdn1-img.vkusvill.ru) — direct works, proxy gets 403
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=5.0, read=8.0, write=3.0, pool=3.0),
                    follow_redirects=True,
                ) as client:
                    resp = await client.get(url, headers=_headers)
                    if resp.status_code == 200 and len(resp.content) > 100:
                        content = resp.content
                        ct = resp.headers.get("content-type", "image/webp")
            except Exception as e:
                logger.warning(f"[IMG-PROXY] CDN direct failed: {e}")
        
        # Non-CDN images (img.vkusvill.ru) — geo-blocked, needs proxy rotation
        if not content:
            proxy_addr = _proxy_manager.get_working_proxy()
            if proxy_addr:
                proxy_url = f"socks5://{proxy_addr}"
                try:
                    async with httpx.AsyncClient(
                        timeout=httpx.Timeout(connect=5.0, read=10.0, write=3.0, pool=3.0),
                        proxy=proxy_url, follow_redirects=True,
                    ) as client:
                        resp = await client.get(url, headers=_headers)
                        if resp.status_code == 200 and len(resp.content) > 100:
                            content = resp.content
                            ct = resp.headers.get("content-type", "image/webp")
                        else:
                            logger.warning(f"[IMG-PROXY] {proxy_addr} returned status {resp.status_code} for {url}")
                except httpx.ConnectError:
                    _proxy_manager.remove_proxy(proxy_addr)
                    logger.warning(f"[IMG-PROXY] {proxy_addr} dead (ConnectError)")
                    # Try next proxy
                    next_addr = _proxy_manager.get_working_proxy()
                    if next_addr:
                        try:
                            async with httpx.AsyncClient(
                                timeout=httpx.Timeout(connect=5.0, read=10.0, write=3.0, pool=3.0),
                                proxy=f"socks5://{next_addr}", follow_redirects=True,
                            ) as client:
                                resp = await client.get(url, headers=_headers)
                                if resp.status_code == 200 and len(resp.content) > 100:
                                    content = resp.content
                                    ct = resp.headers.get("content-type", "image/webp")
                        except Exception:
                            pass
                except Exception as e:
                    logger.warning(f"[IMG-PROXY] {proxy_addr} failed: {e}")

        if not content:
            raise HTTPException(status_code=502, detail="Image fetch failed")

        # Store in cache (evict oldest if full)
        if len(_img_cache) >= _IMG_CACHE_MAX:
            oldest_key = min(_img_cache, key=lambda k: _img_cache[k][2])
            del _img_cache[oldest_key]
        _img_cache[url] = (content, ct, now)
        return Response(
            content=content,
            media_type=ct,
            headers={"Cache-Control": "public, max-age=86400", "X-Cache": "MISS"},
        )
    except HTTPException:
        raise
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Image fetch timeout")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# BUG-S02: Basic client log rate limiter
_client_log_counts: dict = {}  # ip -> (count, window_start)
_CLIENT_LOG_LIMIT = 30  # max logs per minute per IP

@app.post("/api/log")
def client_log(request: Request, payload: dict = Body(default={})):
    """Receive client-side error logs from the miniapp."""
    client_ip = request.client.host if request.client else "unknown"
    now = _time.time()
    entry = _client_log_counts.get(client_ip, (0, now))
    if now - entry[1] > 60:
        _client_log_counts[client_ip] = (1, now)
    else:
        if entry[0] >= _CLIENT_LOG_LIMIT:
            return {"ok": False, "throttled": True}
        _client_log_counts[client_ip] = (entry[0] + 1, entry[1])
    ua = payload.get("ua", "")[:120]
    msg = payload.get("msg", "")[:500]
    level = payload.get("level", "info")[:10]
    logger.info(f"[CLIENT-{level.upper()}] {msg} | UA: {ua}")
    return {"ok": True}


# v1.26 Phase 84.7: per-color staleness thresholds.
# 2026-07-27: migrated backend to a 2 vCPU Oracle box where a full
# red→yellow→green→merge cycle takes ~7 min (green's Chrome render alone
# is 3-6 min under load). At the old 5/5/10 thresholds, red and yellow
# were flagged stale on almost every cycle even though scraping was
# healthy — the cycle itself was longer than the threshold. Raised red
# and yellow to 30 min (well above one full cycle) so the banner reflects
# genuine staleness (scraper actually stuck/dead) rather than normal
# cycle latency on this hardware.
#
# 2026-08-13: green raised 5 → 15 for the same reason. Measured green
# scrape starts on this box: 23:47, 23:52, 00:01, 00:09, 00:14, 00:19,
# 00:24, 00:29 — i.e. ~5 min when cycles run clean but 8-11 min whenever
# one slips (green fails and retries, or the proxy pool stalls a cycle).
# A 5-min threshold is at or below green's own best-case refresh interval,
# so the "источники устарели" banner tripped on healthy cycles. 15 min
# clears normal slippage while still flagging a genuine stall within ~2
# missed refreshes. Green intentionally stays tighter than red/yellow
# because уценка stock churns fastest and a stale green price misleads
# most.
# v1.30 GREEN-UP-01: the green visibility policy lives in its own dependency-free
# module so it is testable without FastAPI and cannot grow a second
# implementation inside the endpoint. Staleness never hides green.
try:  # `uvicorn backend.main:app` (repo root on sys.path)
    from backend.green_visibility import GREEN_HIDDEN_EMPTY_REASONS, green_visibility
    from backend.green_uptime import recent as _uptime_recent
    from backend.green_uptime import record_cycle as _uptime_record_cycle
    from backend.green_uptime import summarize as _uptime_summarize
except ImportError:  # `uvicorn main:app` (backend/ itself on sys.path)
    from green_visibility import GREEN_HIDDEN_EMPTY_REASONS, green_visibility
    from green_uptime import recent as _uptime_recent
    from green_uptime import record_cycle as _uptime_record_cycle
    from green_uptime import summarize as _uptime_summarize


DEFAULT_STALE_THRESHOLDS_MINUTES: dict[str, int] = {
    # green: 45 rather than 15. The green scraper is the fragile one (browser +
    # delivery slot + cart seed) and legitimately takes 1-3 minutes per cycle;
    # one failed cycle used to age the snapshot past 15 minutes and the API then
    # stripped EVERY green card, so the UI showed 0 while green_products.json
    # still held 6-12 real products. Green-price markdowns are stable for far
    # longer than 15 minutes — showing slightly old greens beats showing zero.
    "green": 45,
    # v1.30 (2026-11-20): yellow is a paginated crawl (48 -> 72 -> 96 -> 144 items,
    # each page a fresh DOM read), so one pass can legitimately exceed 30 minutes.
    # Observed 2026-11-20 05:36 MSK: yellow snapshot 32 min old -> marked stale ->
    # the API dropped all 122 yellow cards while the file was fine, and the site
    # showed 43 products instead of 165. A long crawl is not staleness; 45 min
    # matches green's budget and still catches a genuinely dead scraper.
    "yellow": 45,
    # v1.30 (2026-11-21 07:40 MSK): red goes to 45 for the same measured reason. The cycle
    # runs GREEN first, and on a big markdown day green legitimately takes 10+ minutes
    # (observed: modal loaded 48 -> 96 cards, 69 products added), pushing the whole cycle
    # past 30 minutes. Red was then marked stale and the API silently dropped all 57 red
    # cards while red_products.json was intact — the site showed green+yellow only.
    # A slow cycle is not a dead scraper; 45 min matches the other two tiers.
    "red": 45,
}

# Reasons that describe standing debt, not a new failure. The VLESS pool has been empty since
# 18.11 while all three scrapers keep collecting through direct/URnetwork, so reporting it as
# an acute fault every single health check is noise — and noise is how a real fault (gap #11,
# wrongly blamed on egress) gets missed.
_CHRONIC_REASON_PREFIXES: tuple[str, ...] = ("pool_below_min_healthy",)


def _build_source_freshness(
    stale_minutes: int | None = None,
    stale_thresholds: dict[str, int] | None = None,
) -> tuple[dict, list[str], float]:
    """Compute per-source freshness from on-disk mtimes.

    Args:
        stale_minutes: legacy single threshold applied to all 3 colors.
            When provided (not ``None``) it overrides every color, matching
            pre-Phase-84.7 behavior. Kept for back-compat with ad-hoc
            callers (admin scripts, future debug endpoints).
        stale_thresholds: per-color override dict, e.g. ``{"green": 5,
            "yellow": 10}``. Missing colors fall back to
            ``DEFAULT_STALE_THRESHOLDS_MINUTES``. Takes precedence over
            ``stale_minutes`` when both are set.

    Returns: ``(source_freshness, stale_files, latest_mtime)``.
    """
    # Resolve per-color thresholds. Legacy single-int wins back-compat
    # only if the new dict isn't provided.
    if stale_thresholds is not None:
        thresholds = {**DEFAULT_STALE_THRESHOLDS_MINUTES, **stale_thresholds}
    elif stale_minutes is not None:
        thresholds = {color: stale_minutes for color in DEFAULT_STALE_THRESHOLDS_MINUTES}
    else:
        thresholds = dict(DEFAULT_STALE_THRESHOLDS_MINUTES)

    source_freshness = {}
    stale_files = []
    latest_mtime = 0.0

    for color in ("green", "red", "yellow"):
        src = os.path.join(DATA_DIR, f"{color}_products.json")
        exists = os.path.exists(src)
        updated_at = None
        age_min = None
        is_stale = True
        threshold = thresholds[color]

        if exists:
            mtime = os.path.getmtime(src)
            latest_mtime = max(latest_mtime, mtime)
            age_min = round((_time.time() - mtime) / 60, 1)
            updated_at = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
            is_stale = age_min > threshold
            if is_stale:
                # v1.27: ceil instead of round so the displayed integer
                # matches the strict-`>` threshold semantic. age_min=5.4
                # at threshold 5 should display as "6m" (past the limit),
                # not "5m" (which contradicts the stale flag).
                stale_files.append(f"{color} ({math.ceil(age_min):.0f}m)")
        else:
            stale_files.append(f"{color} (missing)")

        source_freshness[color] = {
            "exists": exists,
            "updatedAt": updated_at,
            "ageMinutes": age_min,
            "isStale": is_stale,
            "status": "ok" if exists and not is_stale else ("missing" if not exists else "stale"),
            # v1.26 Phase 84.7: surface the threshold used so admin tools
            # / future UI can show "stale at N min" without re-reading
            # the config.
            "staleThresholdMinutes": threshold,
        }

    return source_freshness, stale_files, latest_mtime


def _compute_empty_reason(source_freshness: dict) -> str:
    """v1.26 Phase 85 UX-EMPTY-01: classify why the products list is empty.

    Returns one of:
      "fresh_deploy"     — every source file is missing. Scrapers haven't
                           run yet (just deployed, or data dir wiped).
                           Frontend shows "Сборщик данных запускается…".
      "all_stale"        — every source file exists but is stale beyond
                           its threshold. Scrapers degraded; staleAll
                           banner already covers most of this case but
                           the empty-list path needs its own copy.
      "genuinely_empty"  — files fresh, scrapes ran cleanly, but
                           VkusVill has no active sales. Rare but real.

    Only meaningful when products list is empty. Caller decides when to
    invoke.
    """
    colors = ("green", "red", "yellow")
    if all(not source_freshness.get(c, {}).get("exists", False) for c in colors):
        return "fresh_deploy"
    if all(source_freshness.get(c, {}).get("isStale", True) for c in colors):
        return "all_stale"
    return "genuinely_empty"


def _load_cycle_state() -> dict:
    cycle_path = os.path.join(DATA_DIR, "scrape_cycle_state.json")
    if not os.path.exists(cycle_path):
        return {"available": False}

    try:
        with open(cycle_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data["available"] = True
            return data
    except Exception as exc:
        return {"available": False, "error": str(exc)}
    return {"available": False}


# ─── v1.19 Reliability (Phase 61 REL-11, REL-12, OBS-01, OBS-02, OBS-03) ─────

_SCHEDULER_STATE_PATH = os.path.join(DATA_DIR, "scheduler_state.json")
_PROXY_EVENTS_PATH = os.path.join(DATA_DIR, "proxy_events.jsonl")
# OBS-02 talks about "merged products.json" but the file actually served
# by /api/products and maintained by the scheduler's merge step is
# `proposals.json` (see PROPOSALS_PATH above). Tracking that one here.
_MERGED_PRODUCTS_PATH = PROPOSALS_PATH
_XRAY_SOCKS_PORT = 10808
_HEALTH_DEEP_RATE_LIMIT_S = 1.0  # 1 req/s/IP
_DEEP_LAST_HIT: dict[str, float] = {}  # ip -> last request monotonic
# 2026-11-21: 15 min was OBS-02's estimate of a cycle, and it is now arithmetically wrong.
# A full cycle is GREEN (which takes 570-800 s on a big markdown day), then RED, then YELLOW —
# 18-20 minutes end to end on 1 vCPU. So the endpoint reported stale_cycle and stale_products
# during every healthy cycle, which is exactly the noise that hid gap #11. 30 and 45 min still
# catch a genuinely stopped scheduler (three missed cycles) without crying wolf in between.
_DEEP_MAX_CYCLE_AGE_S = 30 * 60
_DEEP_MAX_PRODUCTS_AGE_S = 45 * 60
# v1.20 Phase 66 OBS-04: cart-add latency visibility thresholds/windows
_HEALTH_CART_ADD_DEGRADED_P95_MS = 6000
_HEALTH_CART_ADD_UNHEALTHY_P95_MS = 12000
_HEALTH_CART_ADD_WINDOW_1H_S = 3600.0
_HEALTH_CART_ADD_WINDOW_24H_S = 86400.0
_HEALTH_CART_ADD_DOUBLE_ADD_WINDOW_S = 30.0

# v1.21 Phase 69 OBS-06: xray config drift thresholds. Drift is the
# symmetric difference between admitted hosts (data/vless_pool.json) and
# the set of hosts the running xray config references. When drift
# persists > _DEEP_DRIFT_DEGRADED_S, /api/health/deep severity flips to
# degraded; when also cycle age > _DEEP_DRIFT_UNHEALTHY_CYCLE_AGE_S,
# severity flips to unhealthy. First-seen tracking keyed on the exact
# drifted-set so a drift that resolves and re-appears with a different
# set resets the clock.
_DEEP_DRIFT_DEGRADED_S = 300               # 5 min (OBS-06)
_DEEP_DRIFT_UNHEALTHY_CYCLE_AGE_S = 600    # 10 min (OBS-06)
_DRIFT_FIRST_SEEN: dict[frozenset, tuple[float, str]] = {}


def _load_breaker_snapshot() -> dict:
    """Read the scheduler's persisted breaker state. Non-blocking; best-effort.

    Returns a dict with ``state``, ``cooldown_s``, ``fails``, ``available``.
    ``available=False`` when the file is missing or malformed (scheduler
    hasn't booted yet, or the file is corrupt — Phase 60's load-time
    fallback will recreate it on next restart).
    """
    if not os.path.exists(_SCHEDULER_STATE_PATH):
        return {"available": False, "state": "unknown"}
    try:
        with open(_SCHEDULER_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        state = data.get("state", "unknown")
        return {
            "available": True,
            "state": state if state in ("closed", "open", "half_open") else "unknown",
            "cooldown_s": int(data.get("cooldown_s", 0)),
            "fails": int(data.get("fails", 0)),
        }
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return {"available": False, "state": "unknown"}


def _check_xray_listening() -> dict:
    """TCP-probe 127.0.0.1:10808 to confirm the xray SOCKS5 bridge is up."""
    import socket as _socket
    try:
        with _socket.create_connection(("127.0.0.1", _XRAY_SOCKS_PORT), timeout=1.0):
            return {"listening": True, "port": _XRAY_SOCKS_PORT}
    except OSError:
        return {"listening": False, "port": _XRAY_SOCKS_PORT}


def _extract_running_xray_hosts_for_health() -> set[str] | None:
    """Return the host set referenced by the running xray config.

    v1.21 OBS-06. Mirrors :meth:`vless.manager.VlessProxyManager._extract_running_hosts`
    but lives in the backend so ``/api/health/deep`` doesn't have to
    construct a full manager instance on every hit. Returns ``None``
    (distinct from an empty set) on missing or malformed
    ``bin/xray/configs/active.json`` so the drift block stays absent
    rather than reporting spurious "all admitted hosts drifted".
    """
    from pathlib import Path as _Path
    cfg_path = _Path(__file__).resolve().parent.parent / "bin" / "xray" / "configs" / "active.json"
    try:
        with cfg_path.open("r", encoding="utf-8") as fh:
            config = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    hosts: set[str] = set()
    for outbound in config.get("outbounds", []) or []:
        settings = outbound.get("settings") or {}
        for vnext_entry in settings.get("vnext") or []:
            addr = vnext_entry.get("address")
            if isinstance(addr, str) and addr:
                hosts.add(addr)
    return hosts


def _load_admitted_host_set() -> set[str] | None:
    """Return the admitted-host set from ``data/vless_pool.json``.

    v1.21 OBS-06. Returns ``None`` on missing/malformed file so the
    drift block is absent rather than reporting "all outbounds drifted".
    """
    from pathlib import Path as _Path
    pool_path = _Path(__file__).resolve().parent.parent / "data" / "vless_pool.json"
    try:
        with pool_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    hosts: set[str] = set()
    for node in data.get("nodes", []) or []:
        host = node.get("host")
        if isinstance(host, str) and host:
            hosts.add(host)
    return hosts


def _load_current_sale_types() -> dict[str, str]:
    """Return ``{product_id_str: "green" | "red" | "yellow"}`` from today's ``proposals.json``.

    v1.22 Phase 70 UX-BUG-01. Source of truth for "is this product on sale
    right now and what color?" — distinct from ``sale_sessions`` (which is
    sale-continuity truth and can lag by up to one scraper cycle).

    Empty dict on missing/malformed :data:`PROPOSALS_PATH` — search results
    then fall back to the historical ``last_sale_type``, same defensive
    pattern as :func:`_load_admitted_host_set`.
    """
    try:
        with open(PROPOSALS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    products = data.get("products", []) if isinstance(data, dict) else []
    if not isinstance(products, list):
        return out
    for product in products:
        if not isinstance(product, dict):
            continue
        pid = product.get("id")
        ptype = product.get("type")
        if pid is None or not isinstance(ptype, str):
            continue
        if ptype not in ("green", "red", "yellow"):
            continue
        out[str(pid)] = ptype
    return out


def _pool_snapshot_for_health() -> dict:
    """Best-effort pool snapshot via VlessProxyManager.pool_snapshot().

    We lazy-import and instantiate to avoid coupling the HTTP module to
    xray startup on app boot. Returns ``{"available": False}`` if the
    VLESS stack isn't ready (e.g. first request before any pool refresh).
    """
    try:
        from proxy_manager import ProxyManager  # shim -> VlessProxyManager
        pm = ProxyManager(log_func=lambda msg: None)
        snap = pm.pool_snapshot()
        snap["available"] = True
        return snap
    except Exception as exc:  # noqa: BLE001 — health endpoint must never raise
        return {"available": False, "error": type(exc).__name__}


def _last_cycle_age_seconds() -> Optional[float]:
    """Seconds since the last completed cycle was written.

    Reads ``cycle_started_at`` from scrape_cycle_state.json because
    ``cycle_finished_at`` is only populated after merge + notifier; the
    "age" we care about is "how long since scraping worked." ``None`` if
    the state file is missing or unparseable.
    """
    cycle = _load_cycle_state()
    if not cycle.get("available"):
        return None
    ts = cycle.get("cycle_finished_at") or cycle.get("cycle_started_at")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return max(0.0, (datetime.now() - dt).total_seconds())


def _products_mtime_age_seconds() -> Optional[float]:
    """Seconds since the merged ``products.json`` was last written.

    OBS-02 healthy criterion: this should be ≤ 15 min in steady state,
    since the scheduler's full cycle target is 5 min. ``None`` if the
    file is missing.
    """
    if not os.path.exists(_MERGED_PRODUCTS_PATH):
        return None
    try:
        return max(0.0, _time.time() - os.path.getmtime(_MERGED_PRODUCTS_PATH))
    except OSError:
        return None


def _compute_cart_add_block() -> tuple[dict | None, str | None]:
    """Compute the /api/health/deep cart_add block from _cart_add_attempts.

    v1.20 Phase 66 OBS-04. Returns (block, p95_reason). ``block`` is None
    when no attempts resolved in the last hour (zero-traffic is healthy,
    not an outage). ``p95_reason`` is None when p95 is within the healthy
    budget (see 66-CONTEXT.md D7 — only ONE reason is emitted at a time).
    """
    import statistics
    now = _time.time()
    with _cart_add_attempts_lock:
        attempts = list(_cart_add_attempts.values())

    cutoff_1h = now - _HEALTH_CART_ADD_WINDOW_1H_S
    cutoff_24h = now - _HEALTH_CART_ADD_WINDOW_24H_S

    attempts_1h = [a for a in attempts if (a.get("resolved_at") or 0) >= cutoff_1h]
    attempts_24h = [a for a in attempts if (a.get("resolved_at") or 0) >= cutoff_24h]

    if not attempts_1h:
        return None, None

    durations = sorted(a["duration_ms"] for a in attempts_1h if a.get("duration_ms") is not None)
    if durations:
        if len(durations) == 1:
            p50 = p95 = p99 = durations[0]
        elif len(durations) == 2:
            p50 = durations[0]
            p95 = p99 = durations[-1]
        else:
            qs = statistics.quantiles(durations, n=100)
            p50 = int(qs[49])
            p95 = int(qs[94])
            p99 = int(qs[98])
    else:
        p50 = p95 = p99 = 0

    ok_1h = sum(1 for a in attempts_1h if a.get("status") == "success")
    ok_24h = sum(1 for a in attempts_24h if a.get("status") == "success")
    success_rate_1h = round(ok_1h / len(attempts_1h), 4) if attempts_1h else 0.0
    success_rate_24h = round(ok_24h / len(attempts_24h), 4) if attempts_24h else 0.0

    success_1h = [a for a in attempts_1h if a.get("status") == "success"]
    double_add = 0
    for i, a in enumerate(success_1h):
        for b in success_1h[i + 1:]:
            if (
                str(a.get("user_id")) == str(b.get("user_id"))
                and int(a.get("product_id", -1)) == int(b.get("product_id", -2))
                and abs((a.get("resolved_at") or 0) - (b.get("resolved_at") or 0)) <= _HEALTH_CART_ADD_DOUBLE_ADD_WINDOW_S
            ):
                double_add += 1
    double_add_rate_1h = round(double_add / len(success_1h), 4) if success_1h else 0.0

    block = {
        "p50_ms": int(p50),
        "p95_ms": int(p95),
        "p99_ms": int(p99),
        "success_rate_1h": success_rate_1h,
        "success_rate_24h": success_rate_24h,
        "double_add_rate_1h": double_add_rate_1h,
        "window_sample_1h": len(attempts_1h),
        "window_sample_24h": len(attempts_24h),
    }

    reason = None
    if p95 > _HEALTH_CART_ADD_UNHEALTHY_P95_MS:
        reason = f"cart_add_p95_critical:{int(p95)}ms"
    elif p95 > _HEALTH_CART_ADD_DEGRADED_P95_MS:
        reason = f"cart_add_p95_high:{int(p95)}ms"

    return block, reason


def _compute_xray_drift_block(
    pool: dict,
    cycle_age: float | None,
) -> tuple[dict | None, str | None, bool]:
    """Compute the ``xray_drift`` block for ``/api/health/deep``.

    v1.21 Phase 69 OBS-06. Returns ``(block, reason, is_critical)``.

    * ``block`` is ``None`` when the pool snapshot is unavailable, the
      running xray config can't be read, or the admitted host list can't
      be loaded — same no-ledger fallback as :func:`_compute_cart_add_block`.
    * ``reason`` is non-None only when drift has persisted for more than
      :data:`_DEEP_DRIFT_DEGRADED_S` seconds (OBS-06 degraded threshold).
    * ``is_critical`` is True when drift is present AND the last cycle
      age exceeds :data:`_DEEP_DRIFT_UNHEALTHY_CYCLE_AGE_S` — promotes
      severity to ``unhealthy`` in :func:`_build_reliability_snapshot`.

    First-seen tracking uses ``frozenset(drifted_hosts)`` as the key so
    that "drift resolved then a different drift appeared" correctly
    resets the clock (see 69-CONTEXT.md §D4).
    """
    if not pool or not pool.get("available"):
        return None, None, False

    active_set = _extract_running_xray_hosts_for_health()
    if active_set is None:
        return None, None, False

    admitted_set = _load_admitted_host_set()
    if admitted_set is None:
        return None, None, False

    drifted = admitted_set.symmetric_difference(active_set)
    drift_count = len(drifted)
    drifted_sorted = sorted(drifted)

    now_mono = _time.monotonic()
    drifted_key = frozenset(drifted)

    # Prune any stale first-seen entry whose set no longer matches the
    # current drift. Keeps the dict bounded to at most one live entry.
    for stale_key in list(_DRIFT_FIRST_SEEN.keys()):
        if stale_key != drifted_key:
            _DRIFT_FIRST_SEEN.pop(stale_key, None)

    first_seen_iso: str | None = None
    first_seen_mono: float = now_mono
    if drift_count > 0:
        if drifted_key in _DRIFT_FIRST_SEEN:
            first_seen_mono, first_seen_iso = _DRIFT_FIRST_SEEN[drifted_key]
        else:
            first_seen_iso = datetime.now().isoformat(timespec="seconds")
            _DRIFT_FIRST_SEEN[drifted_key] = (now_mono, first_seen_iso)
            first_seen_mono = now_mono

    block = {
        "admitted_hosts": len(admitted_set),
        "active_outbounds": len(active_set),
        "drift_count": drift_count,
        "drifted_hosts": drifted_sorted,
        "first_seen_at": first_seen_iso,
    }

    reason: str | None = None
    is_critical = False
    if drift_count > 0:
        age_s = now_mono - first_seen_mono
        if age_s >= _DEEP_DRIFT_DEGRADED_S:
            reason = f"xray_stale_config:{drift_count}_nodes_drifted"
            if cycle_age is not None and cycle_age > _DEEP_DRIFT_UNHEALTHY_CYCLE_AGE_S:
                is_critical = True

    return block, reason, is_critical


def _build_reliability_snapshot() -> dict:
    """Consolidated v1.19 reliability view used by /api/health/deep + /admin/status.

    Strict OBS-02 compliance. Healthy criteria (all-of):
      1. ``pool_size >= MIN_HEALTHY``
      2. circuit breaker phase ∈ {``closed``, ``half_open``}
      3. last full cycle ≤ 15 min ago
      4. xray process running (TCP probe of 10808)
      5. merged ``products.json`` mtime ≤ 15 min ago

    Severity mapping (OBS-02):
      * 0 failed     -> healthy (HTTP 200)
      * 1-2 failed   -> degraded (HTTP 503)
      * 3+ failed    -> unhealthy (HTTP 503)
      * Critical override (xray dead OR no cycle state ever) -> unhealthy
    """
    pool = _pool_snapshot_for_health()
    breaker = _load_breaker_snapshot()
    xray = _check_xray_listening()
    cycle_age = _last_cycle_age_seconds()
    products_age = _products_mtime_age_seconds()

    reasons: list[str] = []

    # Criterion 4: xray running
    if not xray.get("listening"):
        reasons.append("xray_bridge_not_listening")

    # Criterion 1: pool size
    if pool.get("available"):
        size = int(pool.get("size", 0))
        min_healthy = int(pool.get("min_healthy", 0))
        if size < min_healthy:
            reasons.append(f"pool_below_min_healthy:{size}_lt_{min_healthy}")
    else:
        reasons.append("pool_snapshot_unavailable")

    # Criterion 2: breaker phase ∈ {closed, half_open}
    # Per OBS-02, half_open IS healthy (recovery probe in progress).
    # Only open trips the alert.
    if breaker.get("available"):
        state = breaker.get("state")
        if state == "open":
            reasons.append("breaker_open")
        # half_open is healthy per OBS-02 spec — no reason added
    else:
        reasons.append("breaker_state_unavailable")

    # Criterion 3: last cycle freshness
    if cycle_age is None:
        reasons.append("no_cycle_state")
    elif cycle_age > _DEEP_MAX_CYCLE_AGE_S:
        reasons.append(f"stale_cycle_{int(cycle_age)}s")

    # Criterion 5: products.json mtime
    if products_age is None:
        reasons.append("no_products_file")
    elif products_age > _DEEP_MAX_PRODUCTS_AGE_S:
        reasons.append(f"stale_products_{int(products_age)}s")

    # v1.20 OBS-04: cart-add latency and double-add visibility
    cart_add_block, cart_add_reason = _compute_cart_add_block()
    if cart_add_reason:
        reasons.append(cart_add_reason)

    # v1.21 OBS-06: xray config drift visibility
    drift_block, drift_reason, drift_is_critical = _compute_xray_drift_block(
        pool, cycle_age
    )
    if drift_reason:
        reasons.append(drift_reason)

    # Severity classification per OBS-02
    critical = {"xray_bridge_not_listening", "no_cycle_state"}
    has_critical = any(r in critical for r in reasons) or drift_is_critical
    n_failed = len(reasons)

    # 2026-11-21: the VLESS pool has been empty for days while every scraper still collects
    # (they run direct / through the URnetwork bridge). One chronic reason reported as
    # "degraded" forever trains the operator to ignore this endpoint, and then a real failure
    # hides inside the habit — gap #11 was exactly that: the cron report blamed egress while
    # the actual cause was a JS deadline. So the reasons are split: chronic egress debt is
    # listed separately, and `acute` is true only for reasons that are NOT egress debt.
    # `status` keeps its documented OBS-02 meaning so existing monitors are unaffected.
    chronic_reasons = [r for r in reasons if r.startswith(_CHRONIC_REASON_PREFIXES)]
    acute_reasons = [r for r in reasons if r not in chronic_reasons]

    if n_failed == 0:
        status = "healthy"
    elif has_critical or n_failed >= 3:
        status = "unhealthy"
    else:
        status = "degraded"

    status_note = None
    if status != "healthy" and chronic_reasons and not acute_reasons:
        status_note = "egress_debt_only"

    snapshot = {
        "status": status,
        "status_note": status_note,
        "reasons": reasons,
        "chronic_reasons": chronic_reasons,
        "acute_reasons": acute_reasons,
        "acute": bool(acute_reasons),
        "pool": pool,
        "breaker": breaker,
        "xray": xray,
        "last_cycle_age_s": int(cycle_age) if cycle_age is not None else None,
        "products_age_s": int(products_age) if products_age is not None else None,
        "as_of": datetime.now().isoformat(timespec="seconds"),
    }
    if cart_add_block is not None:
        snapshot["cart_add"] = cart_add_block
    if drift_block is not None:
        snapshot["xray_drift"] = drift_block
    return snapshot


@app.get("/api/health/deep", include_in_schema=True)
def health_deep(request: Request):
    """Unauthenticated deep-health endpoint for external uptime monitors.

    v1.19 REL-11 + OBS-01. Returns HTTP 200 when the stack is producing
    fresh data; HTTP 503 with ``reasons[]`` when degraded or down. Body
    shape is stable across statuses so monitors can parse the JSON
    uniformly.

    Rate limit: 1 req/s/IP (in-memory, per-process). Exceeds -> HTTP 429.
    """
    client_ip = request.client.host if request.client else "unknown"
    now = _time.monotonic()
    last_hit = _DEEP_LAST_HIT.get(client_ip, 0.0)
    if now - last_hit < _HEALTH_DEEP_RATE_LIMIT_S:
        # 429 with minimal body; don't leak rate-limit state
        raise HTTPException(status_code=429, detail="rate_limited")
    _DEEP_LAST_HIT[client_ip] = now
    # Best-effort cleanup of old entries so the dict doesn't grow unbounded
    if len(_DEEP_LAST_HIT) > 10_000:
        cutoff = now - 60.0
        for k in list(_DEEP_LAST_HIT):
            if _DEEP_LAST_HIT[k] < cutoff:
                _DEEP_LAST_HIT.pop(k, None)

    snapshot = _build_reliability_snapshot()
    status_code = 200 if snapshot["status"] == "healthy" else 503
    return JSONResponse(
        snapshot,
        status_code=status_code,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/products", response_model=ProductsResponse)
def get_products(response: Response):
    """Get all products from proposals.json, with live staleness check."""
    # v1.27 hotfix 2026-05-26: prevent edge/CDN/ISP caching. User reported
    # iPad showing 96 greens while phone simultaneously showed 0 — different
    # carriers/POPs were serving different cached snapshots because the
    # default Vercel header was `Cache-Control: public, max-age=0,
    # must-revalidate`. The `public` directive lets ANY shared cache
    # store the response. We replace it with no-store so every request
    # goes back to origin and gets a consistent fresh view.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    try:
        if not os.path.exists(PROPOSALS_PATH):
            # v1.26 Phase 85 UX-EMPTY-01: fresh-deploy path. Pre-fix this
            # raised HTTPException(404), which the frontend surfaced as a
            # generic "network error" toast — users didn't know whether
            # to wait for scrapes or report a bug. Now we return a
            # well-formed empty response with emptyReason="fresh_deploy"
            # so the client can render explicit "Сборщик данных
            # запускается…" copy.
            from datetime import datetime, timezone, timedelta
            _msk = timezone(timedelta(hours=3))
            source_freshness, _, _ = _build_source_freshness()
            return {
                "updatedAt": datetime.now(tz=_msk).strftime("%Y-%m-%d %H:%M:%S"),
                "greenLiveCount": 0,
                "greenMissing": True,
                "greenEmptyReason": "missing",
                "dataStale": True,
                "staleInfo": ["green (missing)", "red (missing)", "yellow (missing)"],
                "sourceFreshness": source_freshness,
                "cycleState": _load_cycle_state(),
                "staleAll": None,
                "emptyReason": "fresh_deploy",
                "products": [],
            }
        # R2-38: Catch partial reads from concurrent writes
        for attempt in range(2):
            try:
                with open(PROPOSALS_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                break
            except json.JSONDecodeError:
                if attempt == 0:
                    import time
                    time.sleep(0.5)  # Retry once after brief pause
                else:
                    raise HTTPException(status_code=500, detail="Invalid JSON data")
        # v1.26 Phase 84.7 / 2026-08-13 update: use per-color defaults from
        # DEFAULT_STALE_THRESHOLDS_MINUTES — green=45, red=30, yellow=30.
        # All three sit above their observed refresh intervals on the
        # current (2 vCPU) Oracle backend — see comment on the constant
        # definition for details.
        source_freshness, stale_files, latest_mtime = _build_source_freshness()
        data["sourceFreshness"] = source_freshness
        data["dataStale"] = len(stale_files) > 0
        data["staleInfo"] = stale_files if stale_files else None
        data["cycleState"] = _load_cycle_state()
        # Override baked updatedAt with the most recent source file mtime
        if latest_mtime > 0:
            from datetime import datetime, timezone, timedelta
            _msk = timezone(timedelta(hours=3))  # Moscow timezone
            data["updatedAt"] = datetime.fromtimestamp(latest_mtime, tz=_msk).strftime("%Y-%m-%d %H:%M:%S")
        # Live greenMissing check (BUG-066: also check empty products, not just file existence)
        #
        # 2026-08-13: greenMissing used to be a bare `len(products) == 0`, and
        # the frontend rendered "требуется авторизация тех. аккаунта" for it
        # unconditionally. That message was wrong most of the time: green
        # уценка legitimately empties out overnight (VkusVill shows its own
        # "Зелёных ценников сейчас нет" banner), while the tech account was
        # perfectly authorized. Now we surface the scraper's recorded reason as
        # greenEmptyReason so the UI can word it honestly:
        #   "source_empty"  — VkusVill has no green items right now (normal)
        #   "unknown_empty" — empty with no such banner; worth investigating
        #                     (markup drift / failed cart seed / auth trouble)
        #   "missing"       — no snapshot file, or it failed to parse
        green_path = os.path.join(DATA_DIR, "green_products.json")
        if not os.path.exists(green_path):
            data["greenMissing"] = True
            data["greenEmptyReason"] = "missing"
        else:
            try:
                with open(green_path, "r", encoding="utf-8") as _gf:
                    _gdata = json.load(_gf)
                _gprods = _gdata.get("products", _gdata) if isinstance(_gdata, dict) else _gdata
                _gempty = len(_gprods) == 0
                data["greenMissing"] = _gempty
                if not _gempty:
                    data["greenEmptyReason"] = None
                elif isinstance(_gdata, dict):
                    # Older snapshots predate empty_reason; treat them as
                    # unknown rather than inventing an auth failure.
                    data["greenEmptyReason"] = _gdata.get("empty_reason") or "unknown_empty"
                else:
                    data["greenEmptyReason"] = "unknown_empty"
            except Exception:
                data["greenMissing"] = True
                data["greenEmptyReason"] = "missing"
        if isinstance(data.get("products"), list):
            for product in data["products"]:
                product["subgroup"] = _sanitize_subgroup_label(product.get("subgroup"))
        # v1.20 Phase 66.1 + v1.24 UX-STALE-01: drop stale-color phantom
        # cards, BUT preserve last-good snapshot when all 3 colors are stale
        # simultaneously (pool-outage scenario — VkusVill hasn't deleted
        # anything; we just can't reach it). When ≤2 colors stale, the old
        # phantom-strip semantics apply (single-color outages = VkusVill may
        # have emptied that color; strip to match their empty-state UX).
        # When all 3 stale, surface a `staleAll` block so the client can
        # render a prominent banner + per-card stale badges instead of
        # showing an empty grid.
        stale_types = {
            color for color, info in source_freshness.items()
            if isinstance(info, dict) and info.get("isStale")
        }
        ALL_COLORS = {"green", "red", "yellow"}
        all_stale = bool(stale_types) and ALL_COLORS.issubset(stale_types)

        # v1.25 OPS-25: admin force-stale-all override. When active,
        # synthesize all-stale response regardless of actual freshness.
        # Use case: deterministic Phase 78 UX regression testing.
        if _FORCE_STALE_ALL_UNTIL and _FORCE_STALE_ALL_UNTIL > _time.time():
            all_stale = True
            stale_types = set(ALL_COLORS)
            # Fake source_freshness so downstream reads see stale state.
            for color in ALL_COLORS:
                existing = source_freshness.get(color) or {}
                source_freshness[color] = {
                    **existing,
                    "isStale": True,
                    "ageMinutes": int(existing.get("ageMinutes") or 30),
                    "status": existing.get("status") or "stale",
                }
            data["sourceFreshness"] = source_freshness
            data["dataStale"] = True

        if all_stale:
            # All 3 sources stale — surface a staleAll block but DO NOT strip.
            # Find the stalest source to report `since` + `ageMinutesMax`.
            oldest_color = None
            oldest_age_m = 0
            oldest_last_update = None
            for color in ALL_COLORS:
                info = source_freshness.get(color) or {}
                age_m = int(info.get("ageMinutes") or 0)
                if age_m > oldest_age_m:
                    oldest_age_m = age_m
                    oldest_color = color
                    # _build_source_freshness uses "updatedAt"; tests may
                    # use "lastUpdate". Check both.
                    oldest_last_update = info.get("updatedAt") or info.get("lastUpdate")
            data["staleAll"] = {
                "since": oldest_last_update,
                "ageMinutesMax": oldest_age_m,
                "oldestColor": oldest_color,
                # Heuristic recovery ETA — one scheduler cycle (~3 min).
                # Not a guarantee; shown to the user as "~N min".
                "estimatedRecoveryS": 180,
            }
        elif stale_types and isinstance(data.get("products"), list):
            # Partial stale — v1.22 Phase 66.1 phantom-strip behavior.
            # Exception for green: stripping it is only correct when VkusVill
            # itself declared the section empty (its "Зелёных ценников сейчас
            # нет" banner → greenEmptyReason == "source_empty"). A merely
            # stale-but-non-empty snapshot means our scraper missed cycles,
            # not that the offers vanished — dropping those cards produced a
            # false "0 зелёных" while the file held real products.
            _strip = set(stale_types)
            if "green" in _strip:
                # v1.30 GREEN-UP-01: one decision point, and it is not staleness.
                _g_visible, _g_reason = green_visibility(
                    is_stale=True,
                    has_snapshot_products=not bool(data.get("greenMissing")),
                    empty_reason=data.get("greenEmptyReason"),
                )
                if _g_visible:
                    _strip.discard("green")
                else:
                    data["greenSuppressed"] = _g_reason
                    print(f"[api] green suppressed: {_g_reason}")
            data["products"] = [
                p for p in data["products"]
                if p.get("type") not in _strip
            ]
        # v1.26 Phase 85 UX-EMPTY-01: when the final products list is
        # empty (after staleness stripping or because the merge wrote
        # an empty payload), classify why. Frontend uses this to render
        # differentiated empty-state copy instead of a generic "items
        # not found" message.
        if isinstance(data.get("products"), list) and len(data["products"]) == 0:
            data["emptyReason"] = _compute_empty_reason(source_freshness)

        # v1.30 GREEN-UP-01: never leave the caller guessing. When green cards
        # are absent from the payload we say why, in the payload itself.
        _green_in_payload = sum(
            1 for p in (data.get("products") or []) if p.get("type") == "green"
        )
        if _green_in_payload:
            data["greenSuppressed"] = None
        else:
            _visible, _reason = green_visibility(
                is_stale="green" in stale_types,
                has_snapshot_products=not bool(data.get("greenMissing")),
                empty_reason=data.get("greenEmptyReason"),
            )
            data["greenSuppressed"] = None if _visible else _reason
            if _visible:
                # Snapshot has products and nothing forbids showing them, yet
                # the payload carries none: that is a bug in this endpoint,
                # never a legitimate empty state.
                data["greenSuppressed"] = "payload_missing_but_snapshot_has_products"
                print("[api] BUG GREEN-UP-01: green visible per snapshot but absent from payload")
        # v1.30 (2026-11-18): greenLiveCount is stamped at merge time; the cards
        # come from the same payload. A green scrape landing between merge and
        # request makes them disagree (seen live: counter 4 over a 1-card list).
        data["greenListedCount"] = _green_in_payload
        _live_green = data.get("greenLiveCount") or 0
        if _live_green and _green_in_payload and _live_green != _green_in_payload:
            data["greenCountMismatch"] = _live_green - _green_in_payload
        else:
            data["greenCountMismatch"] = None
        return data
    except json.JSONDecodeError:
        raise HTTPException(status_code=500, detail="Invalid JSON data")


@app.get("/api/stream")
async def stream_updates():
    """SSE endpoint for live UI updates. Broadcasts 'update' when proposals.json changes."""
    import asyncio
    async def event_generator():
        last_mtime = 0
        ping_counter = 0
        if os.path.exists(PROPOSALS_PATH):
            last_mtime = os.path.getmtime(PROPOSALS_PATH)
            
        try:
            while True:
                await asyncio.sleep(2)  # Check every 2 seconds
                ping_counter += 1
                if os.path.exists(PROPOSALS_PATH):
                    current_mtime = os.path.getmtime(PROPOSALS_PATH)
                    if current_mtime > last_mtime:
                        last_mtime = current_mtime
                        yield "event: update\ndata: {}\n\n"
                        ping_counter = 0
                # BUG-L10: Send keepalive every ~30s to prevent proxy/ALB timeout
                if ping_counter >= 15:
                    yield ": keepalive\n\n"
                    ping_counter = 0
        except asyncio.CancelledError:
            pass  # Client disconnected, clean exit
        except GeneratorExit:
            pass  # Client disconnected, clean exit

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/favorites/{user_id}")
def get_favorites(user_id: str, request: Request):
    _validate_user_header(request, user_id)
    favorites = db.get_user_favorite_products(user_id)
    return {
        "user_id": user_id,
        "favorites": [{"product_id": f.product_id, "product_name": f.product_name} for f in favorites],
    }


@app.post("/api/favorites/{user_id}", response_model=FavoriteResponse)
def toggle_favorite(user_id: str, request: FavoriteRequest, raw_request: Request):
    verified = _validate_user_header(raw_request, user_id)
    enabled = _favorite_push_allowed(user_id, verified)
    state, _ = db.mutate_favorite(user_id, 'product', request.product_id, request.product_name,
                                  request.is_favorite, authorized=verified is True, enabled=enabled,
                                  observed_at_ns=_time.monotonic_ns())
    return FavoriteResponse(product_id=request.product_id, product_name=request.product_name, is_favorite=state)


@app.delete("/api/favorites/{user_id}/{product_id}")
def remove_favorite(user_id: str, product_id: str, request: Request):
    _validate_user_header(request, user_id)
    _, changed = db.mutate_favorite(user_id, 'product', product_id, '', False)
    return {"success": changed, "product_id": product_id}


# ── Category (Group/Subgroup) Favorites (v1.7 FAV-03/FAV-04) ─────

@app.get("/api/favorites/{user_id}/categories")
def get_favorite_categories(user_id: str, request: Request):
    """Get all favorited groups/subgroups for a user."""
    _validate_user_header(request, user_id)
    favs = db.get_user_favorite_categories(user_id)
    return {
        "user_id": user_id,
        "categories": [{"category_key": f.category_key, "category_name": f.category_name} for f in favs],
    }


@app.post("/api/favorites/{user_id}/categories")
def toggle_favorite_category(user_id: str, raw_request: Request, category_key: str = Body(...), category_name: str = Body(...), is_favorite: Optional[bool] = Body(None)):
    """Toggle or set a group/subgroup favorite. category_key: group:X or subgroup:X/Y."""
    verified = _validate_user_header(raw_request, user_id)
    enabled = _favorite_push_allowed(user_id, verified)
    state, _ = db.mutate_favorite(user_id, 'category', category_key, category_name,
                                  is_favorite, authorized=verified is True, enabled=enabled,
                                  observed_at_ns=_time.monotonic_ns())
    return {"category_key": category_key, "category_name": category_name, "is_favorite": state}


@app.delete("/api/favorites/{user_id}/categories/{category_key:path}")
def remove_favorite_category(user_id: str, category_key: str, request: Request):
    _validate_user_header(request, user_id)
    _, changed = db.mutate_favorite(user_id, 'category', category_key, '', False)
    return {"success": changed, "category_key": category_key}


# ── Telegram Account Linking ──────────────────────────────────────

BOT_USERNAME = "green_price_monitor_bot"

class LinkRequest(BaseModel):
    guest_id: str

@app.post("/api/link/generate")
def generate_link(req: LinkRequest):
    """Generate a Telegram deep link token for account linking."""
    if not req.guest_id or not req.guest_id.startswith("guest_"):
        raise HTTPException(400, "Invalid guest ID")
    token = db.store_link_token(req.guest_id)
    link = f"https://t.me/{BOT_USERNAME}?start=link_{token}"
    return {"token": token, "link": link}

@app.get("/api/link/status/{guest_id}")
def link_status(guest_id: str):
    """Check if a guest account has been linked to Telegram."""
    telegram_id = db.get_linked_telegram_id(guest_id)
    # v1.20 PERF-04: on-app-open warmup nudge for linked users only.
    # Non-blocking; anti-spam + race-cancel handled inside the daemon.
    if telegram_id is not None:
        try:
            NUDGE_QUEUE.put_nowait(hash_user_id(str(telegram_id)))
        except Exception:
            logger.debug("keepalive nudge (link_status) dropped", exc_info=False)
    return {"linked": telegram_id is not None, "telegram_id": telegram_id}


@app.post("/api/sync")
def sync_products():
    try:
        if not os.path.exists(PROPOSALS_PATH):
            return {"success": False, "message": "No products file found"}
        with open(PROPOSALS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        products = data.get("products", [])
        product_ids = [str(p["id"]) for p in products if p.get("id")]
        pending_ids = db.get_pending_sale_entry_products(product_ids)
        for pid in product_ids:
            db.mark_product_seen(pid)
        db.mark_pending_sale_entries_surfaced(list(pending_ids))
        new_count = len(pending_ids)
        return {"success": True, "total_products": len(products), "new_products": new_count}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/new-products")
def get_new_products():
    try:
        if not os.path.exists(PROPOSALS_PATH):
            return {"new_products": []}
        with open(PROPOSALS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        products = data.get("products", [])
        new_ids = db.get_pending_sale_entry_products([str(p["id"]) for p in products if p.get("id")])
        new_products = [p for p in products if str(p.get("id")) in new_ids]
        return {"new_products": new_products, "count": len(new_products)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ─── Auth Endpoints ───────────────────────────────────────────────────────────

# ─── Phone-keyed Auth Storage ─────────────────────────────────────────────────

def _phone_auth_dir(phone_10: str) -> str:
    """Return `data/auth/{phone}/` directory path."""
    d = os.path.join(DATA_DIR, "auth", phone_10)
    os.makedirs(d, exist_ok=True)
    return d

def _load_pin_data(phone_10: str) -> dict | None:
    """Load PIN data for a phone, or None."""
    p = os.path.join(_phone_auth_dir(phone_10), "pin.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None

def _save_pin_data(phone_10: str, pin: str, user_id: str):
    """Save PIN data for a phone."""
    p = os.path.join(_phone_auth_dir(phone_10), "pin.json")
    data = {
        "pin_hash": hashlib.sha256((pin + phone_10).encode()).hexdigest(),  # R2-6: Salted with phone
        "user_id": user_id,
        "created_at": _time.time(),
        "attempts": 0,
        "locked_until": 0,
    }
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)

def _phone_cookies_path(phone_10: str) -> str:
    return os.path.join(_phone_auth_dir(phone_10), "cookies.json")

def _phone_has_valid_cookies(phone_10: str) -> bool:
    cp = _phone_cookies_path(phone_10)
    return os.path.exists(cp)

def _save_user_phone_mapping(user_id: str, phone_10: str):
    """Map user_id → phone so cart can find cookies."""
    p = os.path.join(DATA_DIR, "auth", "user_phone_map.json")
    with _phone_map_lock:
        mapping = {}
        if os.path.exists(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    mapping = json.load(f)
            except Exception:
                pass
        mapping[str(user_id)] = phone_10
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(mapping, f, indent=2)

def _get_phone_for_user(user_id: str) -> str | None:
    """Get phone for a user_id from the mapping."""
    p = os.path.join(DATA_DIR, "auth", "user_phone_map.json")
    with _phone_map_lock:  # BUG-L09: prevent TOCTOU race with writer
        if not os.path.exists(p):
            return None
        try:
            with open(p, 'r', encoding='utf-8') as f:
                mapping = json.load(f)
            return mapping.get(str(user_id))
        except Exception:
            return None

def _normalize_phone(phone: str) -> str | None:
    """Normalize phone to 10-digit format."""
    phone = phone.strip()
    for ch in (' ', '-', '(', ')'):
        phone = phone.replace(ch, '')
    if phone.startswith('+7') and len(phone) == 12:
        phone = phone[2:]
    elif phone.startswith('8') and len(phone) == 11:
        phone = phone[1:]
    elif phone.startswith('7') and len(phone) == 11:
        phone = phone[1:]
    if len(phone) == 10 and phone.isdigit():
        return phone
    return None


@app.get("/api/auth/status/{user_id}")
def auth_status(user_id: str):
    """Check if the user is authenticated (has cookies via phone mapping)."""
    phone = _get_phone_for_user(user_id)
    if not phone or not _phone_has_valid_cookies(phone):
        return {"authenticated": False}
    masked = f"***-***-{phone[-4:-2]}-{phone[-2:]}" if len(phone) >= 4 else "***"
    has_pin = _load_pin_data(phone) is not None  # BUG-L08: report PIN state
    return {"authenticated": True, "phone": masked, "has_pin": has_pin}


class AuthPhoneRequest(BaseModel):
    user_id: str
    phone: str
    force_sms: bool = False  # "Новый вход" checkbox


class AuthCodeRequest(BaseModel):
    user_id: str
    code: str


class AuthPinRequest(BaseModel):
    user_id: str
    phone: str
    pin: str


class AuthSetPinRequest(BaseModel):
    user_id: str
    phone: str
    pin: str


class AuthLogoutRequest(BaseModel):
    user_id: str


class AuthCaptchaRequest(BaseModel):
    user_id: str
    captcha_answer: str


class TechLoginRequest(BaseModel):
    phone: str


class TechCodeRequest(BaseModel):
    code: str


async def safe_evaluate(tab, js_code):
    """Helper to catch JS errors in tab.evaluate() which nodriver otherwise swallows."""
    result = await tab.evaluate(js_code)
    # Check for ExceptionDetails in the result (nodriver/CDP specific)
    if isinstance(result, dict) and 'exceptionDetails' in result:
        ex = result['exceptionDetails']['exception']
        msg = ex.get('description', 'Unknown JS error')
        logger.error(f"JS Eval Error: {msg}\nCode: {js_code}")
        raise Exception(f"JavaScript error: {msg}")
    return result


async def solve_captcha_with_gemini(captcha_b64: str, max_retries: int = 1) -> str | None:
    """Try to read captcha text. Tries Groq Vision first, then Gemini, Vision API, Tesseract.
    
    Args:
        captcha_b64: Base64-encoded PNG image of the captcha
        max_retries: Number of retries on failure
        
    Returns:
        Recognized captcha text, or None if all methods failed
    """
    import re as _re
    
    # === Method 0: Groq Vision API (Llama 4 Scout — best for captchas) ===
    groq_key = os.environ.get("GROQ_API_KEY", "")
    if groq_key:
        try:
            import aiohttp
            headers = {
                'Authorization': f'Bearer {groq_key}',
                'Content-Type': 'application/json',
            }
            payload = {
                'model': 'meta-llama/llama-4-scout-17b-16e-instruct',
                'messages': [{
                    'role': 'user',
                    'content': [
                        {'type': 'text', 'text': 'Read the distorted text in this captcha image. Return ONLY the text words, nothing else. No quotes, no explanation.'},
                        {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{captcha_b64}'}}
                    ]
                }],
                'max_tokens': 50,
                'temperature': 0,
            }
            async with aiohttp.ClientSession() as session:
                async with session.post('https://api.groq.com/openai/v1/chat/completions',
                                        json=payload, headers=headers,
                                        timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        text = data['choices'][0]['message']['content'].strip().strip('"\'').strip()
                        # Clean: keep only alpha + spaces
                        text = _re.sub(r'[^a-zA-Z\s]', '', text).strip()
                        text = ' '.join(text.split())
                        if len(text) >= 3:
                            logger.info(f"Groq Vision OCR result: '{text}'")
                            return text
                    else:
                        err = await resp.text()
                        logger.warning(f"Groq API error {resp.status}: {err[:150]}")
        except Exception as e:
            logger.warning(f"Groq Vision failed: {e}")
    else:
        logger.info("No GROQ_API_KEY, skipping Groq Vision")
    
    # === Method 1: Gemini Vision API ===
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if api_key:
        try:
            import aiohttp
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={api_key}"
            payload = {
                "contents": [{"parts": [
                    {"inline_data": {"mime_type": "image/png", "data": captcha_b64}},
                    {"text": "Read the distorted text in this CAPTCHA image. Return ONLY the exact text you see, nothing else. The text consists of English words. Do not add quotes or explanation."}
                ]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 50}
            }
            for attempt in range(max_retries + 1):
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                            if resp.status == 429:
                                logger.warning("Gemini API quota exceeded, falling back to Tesseract")
                                break  # Don't retry on quota — go to Tesseract
                            if resp.status != 200:
                                error_text = await resp.text()
                                logger.warning(f"Gemini API error {resp.status}: {error_text[:200]}")
                                continue
                            data = await resp.json()
                            candidates = data.get("candidates", [])
                            if candidates:
                                text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()
                                if text:
                                    text = text.strip('"\'').strip()
                                    logger.info(f"Gemini captcha OCR result: '{text}'")
                                    return text
                except Exception as e:
                    logger.warning(f"Gemini attempt {attempt + 1} failed: {e}")
        except ImportError:
            logger.warning("aiohttp not available for Gemini")
    else:
        logger.info("No GEMINI_API_KEY, skipping Gemini OCR")
    
    # === Method 2: Google Cloud Vision API (separate quota from Gemini) ===
    if api_key:
        try:
            import aiohttp
            vision_url = f"https://vision.googleapis.com/v1/images:annotate?key={api_key}"
            vision_payload = {
                "requests": [{
                    "image": {"content": captcha_b64},
                    "features": [{"type": "TEXT_DETECTION", "maxResults": 5}]
                }]
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(vision_url, json=vision_payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        annotations = data.get("responses", [{}])[0].get("textAnnotations", [])
                        if annotations:
                            text = annotations[0].get("description", "").strip()
                            if text:
                                # Clean: keep only alpha + spaces
                                import re
                                text = re.sub(r'[^a-zA-Z\s]', '', text).strip()
                                text = ' '.join(text.split())
                                if len(text) >= 3:
                                    logger.info(f"Google Vision OCR result: '{text}'")
                                    return text
                    else:
                        err = await resp.text()
                        logger.warning(f"Vision API error {resp.status}: {err[:150]}")
        except Exception as e:
            logger.warning(f"Vision API failed: {e}")
    
    # === Method 3: Tesseract OCR with tight captcha-only crop ===
    try:
        import pytesseract
        from PIL import Image, ImageFilter, ImageEnhance
        import base64
        from io import BytesIO
        
        logger.info("Trying Tesseract OCR for captcha...")
        
        img_data = base64.b64decode(captcha_b64)
        img = Image.open(BytesIO(img_data))
        orig_w, orig_h = img.size
        
        # Tight crop: just the captcha IMAGE rectangle within the popup
        # The popup has: captcha image at top, then label, input, buttons, footer
        # The captcha image is at ~30-73% width, 16-36% height of the center-crop
        text_crop = img.crop((
            int(orig_w * 0.28),   # Left edge of captcha image
            int(orig_h * 0.12),   # Top edge
            int(orig_w * 0.75),   # Right edge
            int(orig_h * 0.38)    # Bottom edge
        ))
        logger.info(f"Tesseract: tight-cropped captcha image to {text_crop.size} from {img.size}")
        
        # Save debug
        try:
            text_crop.save(os.path.join(DATA_DIR, "tesseract_debug_crop.png"), 'PNG')
        except: pass
        
        # Preprocess: grayscale, sharpen, contrast, scale up
        text_crop = text_crop.convert('L')
        text_crop = text_crop.filter(ImageFilter.SHARPEN)
        enhancer = ImageEnhance.Contrast(text_crop)
        text_crop = enhancer.enhance(1.5)
        text_crop = text_crop.resize((text_crop.width * 2, text_crop.height * 2), Image.LANCZOS)
        
        best_text = ""
        for psm in [7, 6, 13]:
            try:
                raw = pytesseract.image_to_string(text_crop, config=f'--psm {psm} -l eng').strip()
                if raw:
                    import re
                    cleaned = re.sub(r'[^a-zA-Z\s]', '', raw).strip()
                    cleaned = ' '.join(cleaned.split())
                    if len(cleaned) > len(best_text):
                        best_text = cleaned
                        logger.info(f"Tesseract PSM {psm}: '{cleaned}'")
            except: pass
        
        if best_text and len(best_text) >= 3:
            logger.info(f"Tesseract captcha OCR result: '{best_text}'")
            return best_text
        else:
            logger.warning(f"Tesseract: no good result (best: '{best_text}')")
    except ImportError:
        logger.warning("pytesseract not installed")
    except Exception as e:
        logger.warning(f"Tesseract OCR failed: {e}")
    
    return None


async def _keepalive_login_chrome(user_id: str):
    """Background task: ping Chrome JS context every 10s to prevent idle exit."""
    import asyncio as _async
    _fail_count = 0
    logger.info(f"Keepalive started for {user_id}")
    while True:
        await _async.sleep(10)
        entry = _login_sessions.get(user_id)
        if not entry or not entry.get("tab"):
            logger.info(f"Keepalive stopping for {user_id}: session removed")
            return
        try:
            await entry["tab"].evaluate("1+1")
            _fail_count = 0
        except Exception as e:
            _fail_count += 1
            logger.warning(f"Keepalive ping {_fail_count}/3 failed for {user_id}: {e}")
            if _fail_count >= 3:
                logger.error(f"Keepalive giving up for {user_id} after 3 failures")
                return


def _evict_stale_login_sessions():
    """Remove login sessions older than TTL."""
    now = _time.time()
    stale = [k for k, v in _login_sessions.items() if now - v.get("created_at", 0) > _LOGIN_TTL_SECONDS]
    for k in stale:
        entry = _login_sessions.pop(k, None)
        if entry and entry.get("browser"):
            try:
                entry["browser"].stop()
            except Exception:
                pass
        if entry and entry.get("proc"):
            try:
                entry["proc"].kill()
            except Exception:
                pass


@app.post("/api/auth/login")
async def auth_login(req: AuthPhoneRequest):
    """Start login: validate inputs, then launch Chrome in background. Returns job_id immediately."""
    import asyncio
    import time as _time
    import uuid

    user_id = req.user_id
    phone_raw = _normalize_phone(req.phone)
    if not phone_raw:
        raise HTTPException(status_code=400, detail="Некорректный формат телефона. Примеры: 9166076650, +79166076650, 89166076650")

    # R2-3: Rate limit login attempts per phone
    now = _time.time()
    attempts = _login_attempts.get(phone_raw, [])
    attempts = [t for t in attempts if now - t < _LOGIN_RATE_WINDOW]
    if len(attempts) >= _LOGIN_RATE_LIMIT:
        raise HTTPException(status_code=429, detail=f"Слишком много попыток входа. Подождите {int(_LOGIN_RATE_WINDOW / 60)} минут.")
    attempts.append(now)
    _login_attempts[phone_raw] = attempts

    # Check if this phone already has valid cookies + PIN (skip browser!)
    _cookies_path = _phone_cookies_path(phone_raw)
    _has_cookies_or_bak = os.path.exists(_cookies_path) or os.path.exists(_cookies_path + ".bak")
    if not req.force_sms and _has_cookies_or_bak:
        pin_data = _load_pin_data(phone_raw)
        if pin_data and pin_data.get("pin_hash"):
            _save_user_phone_mapping(user_id, phone_raw)
            return {"success": True, "need_pin": True, "message": "Введите PIN-код"}

    # Generate job ID and start background task
    job_id = str(uuid.uuid4())[:8]
    _login_jobs[job_id] = {
        "status": "starting",
        "message": "Запускаем...",
        "result": None,
        "user_id": user_id,
        "phone": phone_raw,
        "created_at": _time.time(),
    }

    # Evict old jobs
    stale_jobs = [k for k, v in _login_jobs.items() if now - v.get("created_at", 0) > _LOGIN_JOB_TTL]
    for k in stale_jobs:
        _login_jobs.pop(k, None)

    asyncio.create_task(_run_login_job(job_id, user_id, phone_raw, req.force_sms))
    return {"success": True, "job_id": job_id, "message": "Запущен вход..."}


@app.get("/api/auth/login/status/{job_id}")
async def auth_login_status(job_id: str):
    """Poll login job progress. Returns current status and message."""
    job = _login_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "status": job["status"],
        "message": job["message"],
        "result": job.get("result"),
    }


async def _run_login_job(job_id: str, user_id: str, phone_raw: str, force_sms: bool):
    """Background task: launch Chrome, fill phone, solve captcha, wait for SMS.
    Updates _login_jobs[job_id] with progress. On success, stores browser in _login_sessions."""
    import nodriver as uc
    import asyncio
    import time as _time
    import sys

    def _update(status: str, message: str):
        _login_jobs[job_id]["status"] = status
        _login_jobs[job_id]["message"] = message

    # R2-4: Cleanup old debug screenshots
    _cleanup_debug_screenshots()

    # Patch nodriver Config (once)
    if not getattr(uc.Config, '_saleapp_patched', False):
        _orig_config_call = uc.Config.__call__
        def _patched_call(self):
            args = _orig_config_call(self)
            return [
                (a + ',LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests,PrivateNetworkAccessForWorkers,PrivateNetworkAccessForNavigations'
                 if a.startswith('--disable-features=') else a)
                for a in args
            ]
        uc.Config.__call__ = _patched_call
        uc.Config._saleapp_patched = True

    # Cleanup existing session for this user
    old_entry = _login_sessions.pop(user_id, None)
    if old_entry and old_entry.get("browser"):
        try:
            old_entry["browser"].stop()
        except Exception:
            pass
    if old_entry and old_entry.get("proc"):
        try:
            old_entry["proc"].kill()
        except Exception:
            pass
    _evict_stale_login_sessions()

    browser = None
    _chrome_proc = None
    _user_data_dir = None
    try:
        import tempfile
        import subprocess as _subp
        import socket as _socket

        _update("launching", "Запускаем браузер...")

        def _find_free_port():
            with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
                s.bind(('127.0.0.1', 0))
                return s.getsockname()[1]

        _debug_port = _find_free_port()
        _user_data_dir = tempfile.mkdtemp(prefix='uc_login_')

        if sys.platform != 'win32':
            # Get proxy for Chrome login (all VkusVill traffic must be proxied)
            _login_proxy = _proxy_manager.get_working_proxy()
            _chrome_args = [
                '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
                '--disable-software-rasterizer',
                '--disable-blink-features=AutomationControlled',
                '--disable-features=IsolateOrigins,site-per-process',
                '--window-size=1280,720', '--lang=ru-RU,ru',
            ]
            if _login_proxy:
                _chrome_args.append(f'--proxy-server=socks5://{_login_proxy}')
                logger.info(f"[LOGIN] Chrome using proxy: {_login_proxy}")
            else:
                logger.warning("[LOGIN] No proxy available — Chrome launching without proxy")

            browser = await uc.start(
                headless=True,
                user_data_dir=_user_data_dir,
                browser_args=_chrome_args,
            )
            _chrome_proc = None
        else:
            _chrome_path = None
            for p in [
                r'C:\Program Files\Google\Chrome\Application\chrome.exe',
                r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
                os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe'),
            ]:
                if os.path.exists(p):
                    _chrome_path = p
                    break
            if not _chrome_path:
                raise RuntimeError("Chrome not found")
            _chrome_proc = _subp.Popen([
                _chrome_path,
                f'--remote-debugging-port={_debug_port}',
                f'--user-data-dir={_user_data_dir}',
                '--window-position=-2400,-2400',
                '--window-size=1280,720',
                '--disable-gpu',
                '--disable-blink-features=AutomationControlled',
                '--disable-infobars',
                '--no-sandbox',
                '--lang=ru-RU,ru',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-features=IsolateOrigins,site-per-process,LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests,PrivateNetworkAccessForWorkers,PrivateNetworkAccessForNavigations',
                'about:blank',
            ], creationflags=_subp.CREATE_NO_WINDOW if sys.platform == 'win32' else 0)

        _update("navigating", "Открываем ВкусВилл...")
        tab = await browser.get('https://vkusvill.ru/personal/')
        await asyncio.sleep(5)

        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_1_init.png"))
        except: pass

        _update("entering_phone", "Вводим номер телефона...")

        input_box = await tab.select('input.js-user-form-checksms-api-phone1', timeout=2)
        if not input_box:
            input_box = await tab.select('input[name="USER_PHONE"]', timeout=2)

        if input_box:
            await input_box.mouse_click()
            await asyncio.sleep(0.5)
            for digit in phone_raw:
                await tab.send(uc.cdp.input_.dispatch_key_event(
                    type_='keyDown', key=digit, text=digit,
                    code=f'Digit{digit}',
                    windows_virtual_key_code=ord(digit),
                    native_virtual_key_code=ord(digit),
                ))
                await asyncio.sleep(0.05)
                await tab.send(uc.cdp.input_.dispatch_key_event(
                    type_='keyUp', key=digit, code=f'Digit{digit}',
                    windows_virtual_key_code=ord(digit),
                    native_virtual_key_code=ord(digit),
                ))
                await asyncio.sleep(0.2)
            await asyncio.sleep(1.0)
        else:
            logger.error("Could not find phone input box on VkusVill login page")

        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_2_phone.png"))
        except: pass

        _update("submitting", "Отправляем форму...")

        submit_btn = await tab.select('button.js-user-form-submit-btn', timeout=2)
        if submit_btn:
            await tab.evaluate("document.querySelector('button.js-user-form-submit-btn').disabled = false;")
            await tab.evaluate("document.querySelector('button.js-user-form-submit-btn').classList.remove('disabled');")
            await submit_btn.click()
        else:
            logger.error("Could not find submit button on VkusVill login page")

        await asyncio.sleep(5)
        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_3_after_click.png"))
        except: pass

        # Check for CAPTCHA
        captcha_detected = False
        try:
            captcha_result = await safe_evaluate(tab, """
                (function() {
                    var html = document.documentElement.outerHTML.toLowerCase();
                    if (html.includes('smartcaptcha') || html.includes('captcha__image') ||
                        html.includes('enter the code from the image') ||
                        html.includes('введите код с картинки')) {
                        return 'CAPTCHA_HTML';
                    }
                    var iframes = document.querySelectorAll('iframe');
                    for (var i = 0; i < iframes.length; i++) {
                        if (iframes[i].src && iframes[i].src.includes('captcha')) return 'CAPTCHA_IFRAME';
                    }
                    var bodyText = document.body ? document.body.innerText : '';
                    if (bodyText.includes('SmartCaptcha') || bodyText.includes('Enter the code')) return 'CAPTCHA_TEXT';
                    return 'NONE';
                })()
            """)
            logger.info(f"Captcha detection result: {captcha_result}")
            if isinstance(captcha_result, str) and captcha_result.startswith('CAPTCHA'):
                captcha_detected = True
        except Exception as _e:
            logger.warning(f"Captcha detection error: {_e}")

        if captcha_detected:
            import base64
            captcha_b64 = None

            captcha_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha.png")
            try:
                await asyncio.wait_for(tab.save_screenshot(captcha_path), timeout=15)
                fsize = os.path.getsize(captcha_path) if os.path.exists(captcha_path) else 0
                logger.info(f"Captcha screenshot saved: {captcha_path}, size={fsize}")

                if fsize > 0:
                    try:
                        from PIL import Image
                        img = Image.open(captcha_path)
                        img_w, img_h = img.size
                        cx, cy = img_w // 2, img_h // 2
                        crop_half_w = min(int(img_w * 0.22), 300)
                        crop_half_h = min(int(img_h * 0.35), 220)
                        crop_x = max(0, cx - crop_half_w)
                        crop_y = max(0, cy - crop_half_h)
                        crop_r = min(img_w, cx + crop_half_w)
                        crop_b = min(img_h, cy + crop_half_h)
                        cropped = img.crop((crop_x, crop_y, crop_r, crop_b))
                        new_w = cropped.width * 3
                        new_h = cropped.height * 3
                        cropped = cropped.resize((new_w, new_h), Image.LANCZOS)
                        crop_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha_crop.png")
                        cropped.save(crop_path, 'PNG')
                        logger.info(f"Center-cropped captcha: {crop_x},{crop_y} -> {crop_r},{crop_b}, scaled 3x to {new_w}x{new_h}")
                        with open(crop_path, 'rb') as f:
                            captcha_b64 = base64.b64encode(f.read()).decode('utf-8')
                    except Exception as crop_err:
                        logger.warning(f"Captcha crop failed, using full screenshot: {crop_err}")

                    if not captcha_b64:
                        with open(captcha_path, 'rb') as f:
                            captcha_b64 = base64.b64encode(f.read()).decode('utf-8')
            except asyncio.TimeoutError:
                logger.warning("save_screenshot timed out after 15s")
            except Exception as _e:
                logger.error(f"Captcha screenshot failed: {_e}")

            if captcha_b64:
                import nodriver.cdp.input_ as cdp_input
                import time as _time2
                auto_solved = False
                auto_start = _time2.monotonic()

                for auto_attempt in range(8):
                    if _time2.monotonic() - auto_start > 120:
                        logger.warning("Auto-solve timed out (>120s)")
                        break

                    _update("solving_captcha", f"Разгадываем капчу (попытка {auto_attempt + 1})...")

                    gemini_answer = await solve_captcha_with_gemini(captcha_b64)
                    if not gemini_answer:
                        logger.info(f"Auto-solve attempt {auto_attempt + 1}: OCR unavailable, retrying...")
                        await asyncio.sleep(1)
                        continue

                    logger.info(f"Auto-solve attempt {auto_attempt + 1}/8: '{gemini_answer}'")

                    try:
                        iframe_bounds = await safe_evaluate(tab, """
                            (function() {
                                var iframes = document.querySelectorAll('iframe');
                                var best = null, bestArea = 0;
                                for (var i = 0; i < iframes.length; i++) {
                                    if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                        var rect = iframes[i].getBoundingClientRect();
                                        var area = rect.width * rect.height;
                                        if (area > bestArea) {
                                            bestArea = area;
                                            best = {x: rect.x, y: rect.y, w: rect.width, h: rect.height, src: iframes[i].src.substring(0, 80)};
                                        }
                                    }
                                }
                                return best ? JSON.stringify(best) : 'NO_IFRAME';
                            })()
                        """)
                    except Exception as iframe_err:
                        logger.warning(f"Iframe detection failed: {iframe_err}")
                        iframe_bounds = 'NO_IFRAME'

                    if not iframe_bounds or iframe_bounds == 'NO_IFRAME':
                        logger.warning("No captcha iframe found for auto-solve")
                        break

                    import json as _json2
                    try:
                        bounds = _json2.loads(iframe_bounds)
                        logger.info(f"Captcha iframe for auto-solve: {iframe_bounds}")
                    except Exception as json_err:
                        logger.warning(f"Iframe bounds JSON parse failed: {json_err}, raw: {iframe_bounds[:100]}")
                        break

                    if not bounds or bounds.get('w', 0) <= 0:
                        logger.warning(f"Captcha iframe has zero size: {bounds}")
                        break

                    ix, iy, iw, ih = bounds['x'], bounds['y'], bounds['w'], bounds['h']
                    input_x = ix + iw * 0.5
                    input_y = iy + ih * 0.53

                    await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=input_x, y=input_y, button=cdp_input.MouseButton.LEFT, click_count=3))
                    await asyncio.sleep(0.05)
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=input_x, y=input_y, button=cdp_input.MouseButton.LEFT, click_count=3))
                    await asyncio.sleep(0.5)

                    await tab.send(cdp_input.dispatch_key_event(type_='keyDown', key='Backspace', code='Backspace'))
                    await tab.send(cdp_input.dispatch_key_event(type_='keyUp', key='Backspace', code='Backspace'))
                    await asyncio.sleep(0.1)

                    for ch in gemini_answer:
                        await tab.send(cdp_input.dispatch_key_event(type_='keyDown', key=ch))
                        await tab.send(cdp_input.dispatch_key_event(type_='char', key=ch, text=ch))
                        await tab.send(cdp_input.dispatch_key_event(type_='keyUp', key=ch))
                        await asyncio.sleep(0.03)

                    logger.info(f"Auto-typed '{gemini_answer}' into captcha")
                    await asyncio.sleep(0.3)

                    submit_x = ix + iw * 0.55
                    submit_y = iy + ih * 0.65
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=submit_x, y=submit_y, button=cdp_input.MouseButton.LEFT, click_count=1))
                    await asyncio.sleep(0.05)
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=submit_x, y=submit_y, button=cdp_input.MouseButton.LEFT, click_count=1))

                    await asyncio.sleep(3)

                    try:
                        still_captcha = await safe_evaluate(tab, """
                            (function() {
                                var iframes = document.querySelectorAll('iframe');
                                for (var i = 0; i < iframes.length; i++) {
                                    if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                        var r = iframes[i].getBoundingClientRect();
                                        if (r.width > 100 && r.height > 100) return true;
                                    }
                                }
                                return false;
                            })()
                        """)
                    except:
                        still_captcha = True

                    if not still_captcha:
                        logger.info(f"Captcha auto-solved successfully with Gemini! Answer: '{gemini_answer}'")
                        auto_solved = True
                        break
                    else:
                        logger.info(f"Auto-solve attempt {auto_attempt + 1} failed (wrong answer: '{gemini_answer}'), retrying...")
                        try:
                            captcha_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha.png")
                            await tab.save_screenshot(captcha_path)
                            captcha_b64 = None
                            from PIL import Image
                            img = Image.open(captcha_path)
                            img_w, img_h = img.size
                            cx, cy = img_w // 2, img_h // 2
                            crop_half_w = min(int(img_w * 0.22), 300)
                            crop_half_h = min(int(img_h * 0.35), 220)
                            cropped = img.crop((max(0, cx - crop_half_w), max(0, cy - crop_half_h),
                                               min(img_w, cx + crop_half_w), min(img_h, cy + crop_half_h)))
                            cropped = cropped.resize((cropped.width * 3, cropped.height * 3), Image.LANCZOS)
                            crop_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha_crop.png")
                            cropped.save(crop_path, 'PNG')
                            with open(crop_path, 'rb') as f:
                                captcha_b64 = base64.b64encode(f.read()).decode('utf-8')
                        except Exception as re_err:
                            logger.warning(f"Re-crop failed: {re_err}")
                            break
                        if not captcha_b64:
                            break

                if auto_solved:
                    logger.info("Auto-solve succeeded, continuing to SMS polling...")
                else:
                    logger.warning(f"All auto-solve attempts exhausted for {user_id}")
                    try:
                        browser.stop()
                    except Exception:
                        pass
                    _login_sessions.pop(user_id, None)
                    _update("error", "Не удалось пройти капчу автоматически. Попробуйте ещё раз.")
                    _login_jobs[job_id]["result"] = {"success": False}
                    return
            # If screenshot failed, continue to SMS polling (might work without captcha)

        # === Handle VkusVill Registration dialog ===
        _update("handling_registration", "Проверяем форму...")
        await asyncio.sleep(2)
        try:
            reg_check = await safe_evaluate(tab, """
                (function() {
                    var body = document.body.innerText;
                    if (body.indexOf('Регистрация') > -1 && body.indexOf('Зарегистрироваться') > -1) {
                        return 'REGISTRATION';
                    }
                    return 'NO';
                })()
            """)
            if reg_check == 'REGISTRATION':
                logger.info("Registration form detected — filling name via CDP and submitting")
                import nodriver.cdp.input_ as cdp_input
                
                # Find the name input field position and the Register button position
                positions = await safe_evaluate(tab, """
                    (function() {
                        var result = {input: null, button: null};
                        // Find Register button first
                        var btns = document.querySelectorAll('button, [role="button"]');
                        for (var i = 0; i < btns.length; i++) {
                            if (btns[i].textContent.trim().indexOf('Зарегистрироваться') > -1) {
                                var r = btns[i].getBoundingClientRect();
                                result.button = {x: r.x + r.width/2, y: r.y + r.height/2};
                                break;
                            }
                        }
                        // Find ALL visible inputs and pick the one closest above the Register button
                        // IMPORTANT: must also be horizontally aligned with button (in same modal)
                        var inputs = document.querySelectorAll('input');
                        var bestInput = null, bestDist = 999;
                        for (var i = 0; i < inputs.length; i++) {
                            var r = inputs[i].getBoundingClientRect();
                            if (r.width < 50 || r.height < 10 || r.top < 0) continue;
                            var t = inputs[i].type || 'text';
                            if (t === 'hidden' || t === 'checkbox' || t === 'radio' || t === 'submit') continue;
                            // Must be above the button, within reasonable Y distance, AND horizontally aligned
                            if (result.button && r.y < result.button.y && (result.button.y - r.y) < 200) {
                                var inputCx = r.x + r.width/2;
                                var xDist = Math.abs(inputCx - result.button.x);
                                if (xDist > 200) continue;  // Too far horizontally = different modal/form
                                var dist = result.button.y - r.y;
                                if (dist < bestDist) {
                                    bestDist = dist;
                                    bestInput = {x: inputCx, y: r.y + r.height/2};
                                }
                            }
                        }
                        result.input = bestInput;
                        return JSON.stringify(result);
                    })()
                """)
                
                import json as _json3
                try:
                    pos = _json3.loads(positions) if isinstance(positions, str) else {}
                except:
                    pos = {}
                
                input_pos = pos.get('input')
                btn_pos = pos.get('button')
                logger.info(f"Registration positions: input={input_pos}, button={btn_pos}")
                
                if input_pos:
                    # Click the name input field
                    ix, iy = input_pos['x'], input_pos['y']
                elif btn_pos:
                    # Fallback: the name input is ~60px above the Register button
                    ix, iy = btn_pos['x'], btn_pos['y'] - 60
                    logger.info(f"Input not found via JS, using fallback position ({ix}, {iy})")
                else:
                    ix, iy = None, None
                
                if ix is not None:
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=ix, y=iy, button=cdp_input.MouseButton.LEFT, click_count=1))
                    await asyncio.sleep(0.05)
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=ix, y=iy, button=cdp_input.MouseButton.LEFT, click_count=1))
                    await asyncio.sleep(0.3)
                    
                    # Type name using CDP key events (Cyrillic)
                    name = "Покупатель"
                    for ch in name:
                        await tab.send(cdp_input.dispatch_key_event(type_='keyDown', key=ch))
                        await tab.send(cdp_input.dispatch_key_event(type_='char', key=ch, text=ch))
                        await tab.send(cdp_input.dispatch_key_event(type_='keyUp', key=ch))
                        await asyncio.sleep(0.03)
                    
                    logger.info(f"Typed name '{name}' via CDP at ({ix}, {iy})")
                    await asyncio.sleep(0.5)
                
                if btn_pos:
                    # Click Register button
                    bx, by = btn_pos['x'], btn_pos['y']
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=bx, y=by, button=cdp_input.MouseButton.LEFT, click_count=1))
                    await asyncio.sleep(0.05)
                    await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=bx, y=by, button=cdp_input.MouseButton.LEFT, click_count=1))
                    logger.info("Clicked 'Зарегистрироваться' via CDP")
                    await asyncio.sleep(3)
                else:
                    logger.warning("Register button position not found")
        except Exception as reg_err:
            logger.warning(f"Registration form handling failed: {reg_err}")

        # === After registration, VkusVill returns to login form ===
        # We need to click "Продолжить" again to trigger SMS dispatch.
        await asyncio.sleep(2)
        try:
            post_reg_check = await safe_evaluate(tab, """
                (function() {
                    var body = document.body.innerText;
                    if (body.indexOf('Продолжить') > -1 && body.indexOf('номер телефона') > -1) return 'LOGIN_FORM';
                    if (body.indexOf('Получить код') > -1) return 'LOGIN_FORM';
                    if (body.indexOf('Введите код') > -1) return 'SMS_OK';
                    return 'OTHER';
                })()
            """)
            if post_reg_check == 'LOGIN_FORM':
                logger.info("Post-registration: login form detected, clicking Продолжить/Получить код again")
                # Click the submit button 
                await safe_evaluate(tab, """
                    (function() {
                        var btns = document.querySelectorAll('button, [role="button"]');
                        for (var i = 0; i < btns.length; i++) {
                            var t = btns[i].textContent.trim();
                            if (t.indexOf('Продолжить') > -1 || t.indexOf('Получить код') > -1) {
                                btns[i].click();
                                return 'CLICKED';
                            }
                        }
                        return 'NOT_FOUND';
                    })()
                """)
                logger.info("Clicked Продолжить after registration")
                await asyncio.sleep(5)  # Wait for VkusVill to process
                
                # Check if another captcha appeared
                captcha_check2 = await safe_evaluate(tab, """
                    (function() {
                        var iframes = document.querySelectorAll('iframe');
                        for (var i = 0; i < iframes.length; i++) {
                            if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                var r = iframes[i].getBoundingClientRect();
                                if (r.width > 100 && r.height > 100) return 'CAPTCHA';
                            }
                        }
                        return 'NO_CAPTCHA';
                    })()
                """)
                if captcha_check2 == 'CAPTCHA':
                    logger.info("Second captcha appeared after registration — solving (up to 3 attempts)...")
                    for _cap2_attempt in range(3):
                     # Take screenshot, crop, solve again
                     try:
                        captcha_path2 = os.path.join(DATA_DIR, f"login_{user_id}_captcha2_{_cap2_attempt}.png")
                        await tab.save_screenshot(captcha_path2)
                        from PIL import Image
                        img2 = Image.open(captcha_path2)
                        w2, h2 = img2.size
                        cx2, cy2 = w2 // 2, h2 // 2
                        chw2 = min(int(w2 * 0.22), 300)
                        chh2 = min(int(h2 * 0.35), 220)
                        crop2 = img2.crop((max(0, cx2-chw2), max(0, cy2-chh2), min(w2, cx2+chw2), min(h2, cy2+chh2)))
                        crop2 = crop2.resize((crop2.width*3, crop2.height*3), Image.LANCZOS)
                        crop2_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha2_crop_{_cap2_attempt}.png")
                        crop2.save(crop2_path, 'PNG')
                        with open(crop2_path, 'rb') as f:
                            captcha_b64_2 = base64.b64encode(f.read()).decode('utf-8')
                        answer2 = await solve_captcha_with_gemini(captcha_b64_2)
                        if answer2:
                            logger.info(f"Second captcha OCR attempt {_cap2_attempt+1}: '{answer2}'")
                            import nodriver.cdp.input_ as cdp_input
                            # Find captcha iframe and type
                            ifb2 = await safe_evaluate(tab, """
                                (function() {
                                    var iframes = document.querySelectorAll('iframe');
                                    var best = null, bestArea = 0;
                                    for (var i = 0; i < iframes.length; i++) {
                                        if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                            var r = iframes[i].getBoundingClientRect();
                                            var a = r.width * r.height;
                                            if (a > bestArea) { bestArea = a; best = {x:r.x,y:r.y,w:r.width,h:r.height}; }
                                        }
                                    }
                                    return best ? JSON.stringify(best) : 'NO';
                                })()
                            """)
                            import json as _json4
                            try:
                                b2 = _json4.loads(ifb2) if isinstance(ifb2, str) and ifb2 != 'NO' else None
                            except:
                                b2 = None
                            if b2:
                                cx2 = b2['x'] + b2['w'] * 0.5
                                cy2 = b2['y'] + b2['h'] * 0.53
                                await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=cx2, y=cy2, button=cdp_input.MouseButton.LEFT, click_count=3))
                                await asyncio.sleep(0.05)
                                await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=cx2, y=cy2, button=cdp_input.MouseButton.LEFT, click_count=3))
                                await asyncio.sleep(0.5)
                                for ch in answer2:
                                    await tab.send(cdp_input.dispatch_key_event(type_='keyDown', key=ch))
                                    await tab.send(cdp_input.dispatch_key_event(type_='char', key=ch, text=ch))
                                    await tab.send(cdp_input.dispatch_key_event(type_='keyUp', key=ch))
                                    await asyncio.sleep(0.03)
                                logger.info(f"Typed second captcha answer '{answer2}'")
                                await asyncio.sleep(0.3)
                                sx2 = b2['x'] + b2['w'] * 0.55
                                sy2 = b2['y'] + b2['h'] * 0.65
                                await tab.send(cdp_input.dispatch_mouse_event(type_='mousePressed', x=sx2, y=sy2, button=cdp_input.MouseButton.LEFT, click_count=1))
                                await asyncio.sleep(0.05)
                                await tab.send(cdp_input.dispatch_mouse_event(type_='mouseReleased', x=sx2, y=sy2, button=cdp_input.MouseButton.LEFT, click_count=1))
                                logger.info(f"Submitted second captcha (attempt {_cap2_attempt+1})")
                                await asyncio.sleep(5)
                                # Check if captcha is gone (solved correctly)
                                still_captcha = await safe_evaluate(tab, """
                                    (function() {
                                        var iframes = document.querySelectorAll('iframe');
                                        for (var i = 0; i < iframes.length; i++) {
                                            if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                                var r = iframes[i].getBoundingClientRect();
                                                if (r.width > 100 && r.height > 100) return 'CAPTCHA';
                                            }
                                        }
                                        return 'NO';
                                    })()
                                """)
                                if still_captcha != 'CAPTCHA':
                                    logger.info(f"Second captcha solved on attempt {_cap2_attempt+1}!")
                                    break
                                else:
                                    logger.warning(f"Second captcha attempt {_cap2_attempt+1} failed (wrong answer: '{answer2}'), refreshing...")
                                    await asyncio.sleep(2)
                                    continue
                     except Exception as cap2_err:
                        logger.warning(f"Second captcha attempt {_cap2_attempt+1} failed: {cap2_err}")
                        if _cap2_attempt < 2:
                            await asyncio.sleep(2)
                            continue
            elif post_reg_check == 'SMS_OK':
                logger.info("Post-registration: SMS input already visible!")
        except Exception as post_reg_err:
            logger.warning(f"Post-registration check failed: {post_reg_err}")
        # Immediate rate-limit check — the error dialog appears right after click
        # (don't wait 30s to tell the user their number is blocked)
        # Use safe_evaluate to handle ExceptionDetails from nodriver
        try:
            page_text = await safe_evaluate(tab, "document.body.innerText")
            if isinstance(page_text, str):
                if 'заблокирован' in page_text or 'суточный лимит' in page_text:
                    try:
                        await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_4_rate_limit.png"))
                    except: pass
                    try: browser.stop()
                    except Exception: pass
                    _update("error", "Ваш номер заблокирован для отправки SMS. Исчерпан суточный лимит (4 запроса). Попробуйте завтра.")
                    _login_jobs[job_id]["result"] = {"success": False}
                    return
                if 'Превышено количество попыток' in page_text:
                    try:
                        await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_4_rate_limit.png"))
                    except: pass
                    try: browser.stop()
                    except Exception: pass
                    _update("error", "Превышено количество попыток. Запросите новую СМС через 3 минуты.")
                    _login_jobs[job_id]["result"] = {"success": False}
                    return
        except Exception:
            pass  # If early check fails, continue to polling loop

        # Wait up to 30s for ACTUAL page transition to SMS code input
        _update("waiting_sms", "Ожидаем SMS...")
        sms_found = False
        for _ in range(30):
            await asyncio.sleep(1)
            try:
                result = await safe_evaluate(tab, """
                    (function() {
                        var sms = document.querySelector('input[name="SMS"]');
                        var smsVisible = sms ? (sms.offsetParent !== null &&
                                                sms.getBoundingClientRect().height > 0) : false;
                        var codeText = document.body.innerText.includes('Введите код');
                        // Check for rate limit error popup
                        var rateLimit = document.body.innerText.includes('Превышено количество попыток');
                        var dailyBlock = document.body.innerText.includes('заблокирован') ||
                                         document.body.innerText.includes('суточный лимит');
                        if (rateLimit || dailyBlock) return 'RATE_LIMIT:' + (dailyBlock ? 'DAILY' : 'SESSION');
                        return smsVisible || codeText ? 'OK' : false;
                    })()
                """)
            except Exception:
                result = None
            if isinstance(result, str) and result.startswith('RATE_LIMIT'):
                try:
                    await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_4_rate_limit.png"))
                except: pass
                try: browser.stop()
                except Exception: pass
                msg = "Ваш номер заблокирован для отправки SMS. Исчерпан суточный лимит (4 запроса). Попробуйте завтра." if 'DAILY' in result else "Превышено количество попыток. Запросите новую СМС через 3 минуты."
                _update("error", msg)
                _login_jobs[job_id]["result"] = {"success": False}
                return
            if result == 'OK':
                sms_found = True
                break

        if not sms_found:
            try:
                await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_4_no_sms.png"))
            except: pass
            try: browser.stop()
            except Exception: pass
            _update("error", "Не удалось отправить SMS. Попробуйте позже.")
            _login_jobs[job_id]["result"] = {"success": False}
            return

        # Take success screenshot showing SMS code input screen
        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_4_sms_ok.png"))
        except: pass

        _login_sessions[user_id] = {
            "browser": browser,
            "tab": tab,
            "phone": phone_raw,
            "force_sms": force_sms,
            "created_at": _time.time(),
            "proc": _chrome_proc,
            "profile_dir": _user_data_dir,
        }
        # Start keepalive to prevent Chrome from dying while user types SMS code
        import asyncio as _ka_asyncio
        _ka_asyncio.create_task(_keepalive_login_chrome(user_id))

        _update("done", "SMS отправлено. Введите код из SMS.")
        _login_jobs[job_id]["result"] = {"success": True, "need_pin": False}
        return

    except Exception as e:
        import traceback
        logger.error(f"Login job error: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        if browser:
            try: browser.stop()
            except Exception: pass
        if _chrome_proc:
            try: _chrome_proc.kill()
            except Exception: pass
        if _user_data_dir:
            import shutil
            try: shutil.rmtree(_user_data_dir, ignore_errors=True)
            except Exception: pass
        _update("error", "Ошибка при попытке входа. Попробуйте ещё раз.")
        _login_jobs[job_id]["result"] = {"success": False}


@app.post("/api/auth/captcha")
async def auth_captcha(req: AuthCaptchaRequest):
    """Submit captcha answer to VkusVill and wait for SMS code input."""
    import asyncio

    user_id = req.user_id
    entry = _login_sessions.get(user_id)
    if not entry or not entry.get("awaiting_captcha"):
        raise HTTPException(status_code=400, detail="Нет активной капчи. Начните вход заново.")

    tab = entry["tab"]
    browser = entry["browser"]
    answer = req.captcha_answer.strip()

    if not answer:
        raise HTTPException(status_code=400, detail="Введите ответ на капчу")

    try:
        # First, dump page info for debugging
        page_info = await safe_evaluate(tab, """
            (function() {
                var iframes = document.querySelectorAll('iframe');
                var info = 'Iframes: ' + iframes.length;
                for (var i = 0; i < iframes.length; i++) {
                    info += ' | src=' + (iframes[i].src || 'none').substring(0, 100);
                }
                var inputs = document.querySelectorAll('input');
                info += ' | Inputs: ' + inputs.length;
                for (var j = 0; j < inputs.length; j++) {
                    info += ' | ' + inputs[j].type + ':' + (inputs[j].placeholder || '').substring(0, 50);
                }
                return info;
            })()
        """)
        logger.info(f"Page info for captcha: {page_info}")

        # Try main page first
        typed_ok = await safe_evaluate(tab, f"""
            (function() {{
                var inp = document.querySelector('input[placeholder*="letters"], input[placeholder*="букв"], input[placeholder*="Uppercase"], input[placeholder*="code"]');
                if (!inp) {{
                    var inputs = document.querySelectorAll('input[type="text"], input:not([type])');
                    for (var i = 0; i < inputs.length; i++) {{
                        var p = inputs[i].closest('[class*="captcha"], [class*="Captcha"], [class*="SmartCaptcha"]');
                        if (p) {{ inp = inputs[i]; break; }}
                    }}
                }}
                if (inp) {{
                    inp.focus();
                    inp.value = '';
                    var nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                    nativeInputValueSetter.call(inp, '{answer}');
                    inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    return 'OK';
                }}
                return 'NOT_FOUND';
            }})()
        """)
        logger.info(f"Main page captcha input result: {typed_ok}")

        # If not found on main page, try clicking into the captcha iframe input via CDP Input events
        # Cross-origin iframes block JS access, but CDP Input events work at browser level
        if typed_ok != 'OK':
            logger.info("Captcha input not on main page, using CDP Input events to click/type into iframe...")
            try:
                import nodriver.cdp.input_ as cdp_input
                
                # Get the iframe bounding box from the main page
                iframe_bounds = await safe_evaluate(tab, """
                    (function() {
                        var iframes = document.querySelectorAll('iframe');
                        for (var i = 0; i < iframes.length; i++) {
                            if (iframes[i].src && iframes[i].src.indexOf('advanced') > -1 && iframes[i].src.indexOf('captcha') > -1) {
                                var rect = iframes[i].getBoundingClientRect();
                                return JSON.stringify({x: rect.x, y: rect.y, w: rect.width, h: rect.height, src: iframes[i].src.substring(0, 80)});
                            }
                        }
                        // Fallback: try any captcha iframe
                        for (var i = 0; i < iframes.length; i++) {
                            if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                                var rect = iframes[i].getBoundingClientRect();
                                return JSON.stringify({x: rect.x, y: rect.y, w: rect.width, h: rect.height, src: iframes[i].src.substring(0, 80)});
                            }
                        }
                        return 'NO_CAPTCHA_IFRAME';
                    })()
                """)
                logger.info(f"Captcha iframe bounds: {iframe_bounds}")
                
                if iframe_bounds and iframe_bounds != 'NO_CAPTCHA_IFRAME':
                    import json as _json
                    try:
                        bounds = _json.loads(iframe_bounds)
                    except:
                        bounds = None
                    
                    if bounds and bounds.get('w', 0) > 0:
                        iframe_x = bounds['x']
                        iframe_y = bounds['y']
                        iframe_w = bounds['w']
                        iframe_h = bounds['h']
                        
                        # The captcha popup is centered in the iframe.
                        # Based on actual screenshots of the SmartCaptcha layout:
                        # - Captcha image: ~25-35% from top
                        # - "Enter the code" text: ~45% from top
                        # - Input field: ~53% from top (this is where we need to click!)
                        # - Submit button: ~66% from top
                        input_x = iframe_x + iframe_w * 0.5
                        input_y = iframe_y + iframe_h * 0.53
                        
                        logger.info(f"Clicking captcha input at ({input_x}, {input_y}) iframe=({iframe_x},{iframe_y},{iframe_w}x{iframe_h})")
                        
                        # Triple-click to focus and select all existing text in input
                        await tab.send(cdp_input.dispatch_mouse_event(
                            type_='mousePressed',
                            x=input_x,
                            y=input_y,
                            button=cdp_input.MouseButton.LEFT,
                            click_count=3
                        ))
                        await asyncio.sleep(0.05)
                        await tab.send(cdp_input.dispatch_mouse_event(
                            type_='mouseReleased',
                            x=input_x,
                            y=input_y,
                            button=cdp_input.MouseButton.LEFT,
                            click_count=3
                        ))
                        await asyncio.sleep(0.5)
                        
                        # Delete any selected text
                        await tab.send(cdp_input.dispatch_key_event(type_='keyDown', key='Backspace', code='Backspace'))
                        await tab.send(cdp_input.dispatch_key_event(type_='keyUp', key='Backspace', code='Backspace'))
                        await asyncio.sleep(0.1)
                        
                        # Type each character — keyDown (no text), char (inserts text), keyUp
                        for ch in answer:
                            await tab.send(cdp_input.dispatch_key_event(
                                type_='keyDown',
                                key=ch
                            ))
                            await tab.send(cdp_input.dispatch_key_event(
                                type_='char',
                                key=ch,
                                text=ch
                            ))
                            await tab.send(cdp_input.dispatch_key_event(
                                type_='keyUp',
                                key=ch
                            ))
                            await asyncio.sleep(0.03)
                        
                        logger.info(f"Typed captcha answer '{answer}' via CDP Input events")
                        await asyncio.sleep(0.3)
                        
                        # Take screenshot to verify typing worked
                        try:
                            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_5a_after_typing.png"))
                        except: pass
                        
                        # Now click submit — right-of-center (icons left, button right)
                        submit_x = iframe_x + iframe_w * 0.55
                        submit_y = iframe_y + iframe_h * 0.65
                        
                        logger.info(f"Clicking captcha submit at ({submit_x}, {submit_y})")
                        
                        await tab.send(cdp_input.dispatch_mouse_event(
                            type_='mousePressed',
                            x=submit_x,
                            y=submit_y,
                            button=cdp_input.MouseButton.LEFT,
                            click_count=1
                        ))
                        await asyncio.sleep(0.05)
                        await tab.send(cdp_input.dispatch_mouse_event(
                            type_='mouseReleased',
                            x=submit_x,
                            y=submit_y,
                            button=cdp_input.MouseButton.LEFT,
                            click_count=1
                        ))
                        
                        typed_ok = 'OK'
                        logger.info("CDP Input events: typed answer and clicked submit")

            except Exception as te:
                logger.error(f"CDP Input events failed: {te}", exc_info=True)

        if typed_ok != 'OK':
            logger.error(f"Could not find captcha input field anywhere. Last result: {typed_ok}")
            raise HTTPException(status_code=500, detail="Не найдено поле ввода капчи. Попробуйте заново.")

        await asyncio.sleep(0.5)

        # Submit was already clicked via CDP Input events above
        # No need for separate tab.select — the button is in a cross-origin iframe

        await asyncio.sleep(5)  # Wait for captcha validation + SMS trigger

        # DEBUG screenshot
        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_5_after_captcha.png"))
        except: pass

        # Check if captcha was wrong (captcha still visible)
        # Note: captcha is in a cross-origin iframe, so document.body.innerText
        # won't contain SmartCaptcha text. Check for iframe presence instead.
        try:
            still_captcha = await safe_evaluate(tab, """
                (function() {
                    var iframes = document.querySelectorAll('iframe');
                    for (var i = 0; i < iframes.length; i++) {
                        if (iframes[i].src && iframes[i].src.indexOf('captcha') > -1) {
                            var r = iframes[i].getBoundingClientRect();
                            if (r.width > 100 && r.height > 100) return true;
                        }
                    }
                    var t = document.body.innerText;
                    return t.includes('SmartCaptcha') || t.includes('Enter the code from the image') || t.includes('Введите код с картинки');
                })()
            """)
            if still_captcha:
                # Captcha still showing — wrong answer or typing failed. Take new screenshot + crop
                import base64
                captcha_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha.png")
                await tab.save_screenshot(captcha_path)
                captcha_b64 = None
                try:
                    from PIL import Image
                    img = Image.open(captcha_path)
                    img_w, img_h = img.size
                    cx, cy = img_w // 2, img_h // 2
                    crop_half_w = min(int(img_w * 0.22), 300)
                    crop_half_h = min(int(img_h * 0.35), 220)
                    cropped = img.crop((max(0, cx - crop_half_w), max(0, cy - crop_half_h),
                                       min(img_w, cx + crop_half_w), min(img_h, cy + crop_half_h)))
                    cropped = cropped.resize((cropped.width * 3, cropped.height * 3), Image.LANCZOS)
                    crop_path = os.path.join(DATA_DIR, f"login_{user_id}_captcha_crop.png")
                    cropped.save(crop_path, 'PNG')
                    with open(crop_path, 'rb') as f:
                        captcha_b64 = base64.b64encode(f.read()).decode('utf-8')
                except Exception:
                    pass
                if not captcha_b64:
                    with open(captcha_path, 'rb') as f:
                        captcha_b64 = base64.b64encode(f.read()).decode('utf-8')
                return {
                    "success": True,
                    "need_captcha": True,
                    "captcha_image": f"data:image/png;base64,{captcha_b64}",
                    "message": "Неверная капча. Попробуйте ещё раз.",
                }
        except Exception:
            pass

        # Check for rate limit
        try:
            page_text = await safe_evaluate(tab, "document.body.innerText")
            if isinstance(page_text, str):
                if 'заблокирован' in page_text or 'суточный лимит' in page_text:
                    try: browser.stop()
                    except: pass
                    _login_sessions.pop(user_id, None)
                    raise HTTPException(status_code=429, detail="Исчерпан суточный лимит SMS. Попробуйте завтра.")
        except HTTPException:
            raise
        except Exception:
            pass

        # Wait up to 30s for SMS code input to appear
        sms_found = False
        for _ in range(30):
            await asyncio.sleep(1)
            try:
                result = await safe_evaluate(tab, """
                    (function() {
                        var sms = document.querySelector('input[name="SMS"]');
                        var smsVisible = sms ? (sms.offsetParent !== null &&
                                                sms.getBoundingClientRect().height > 0) : false;
                        var codeText = document.body.innerText.includes('Введите код');
                        var rateLimit = document.body.innerText.includes('Превышено количество попыток');
                        var dailyBlock = document.body.innerText.includes('заблокирован');
                        if (rateLimit || dailyBlock) return 'RATE_LIMIT';
                        return smsVisible || codeText ? 'OK' : false;
                    })()
                """)
            except Exception:
                result = None
            if result == 'RATE_LIMIT':
                try: browser.stop()
                except: pass
                _login_sessions.pop(user_id, None)
                raise HTTPException(status_code=429, detail="Превышено количество попыток. Попробуйте через 3 минуты.")
            if result == 'OK':
                sms_found = True
                break

        if not sms_found:
            try:
                await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_6_no_sms.png"))
            except: pass
            try: browser.stop()
            except: pass
            _login_sessions.pop(user_id, None)
            raise HTTPException(status_code=500, detail="Не удалось отправить SMS после капчи. Попробуйте позже.")

        # Success! SMS input appeared. Update session state.
        entry["awaiting_captcha"] = False
        try:
            await tab.save_screenshot(os.path.join(DATA_DIR, f"login_{user_id}_6_sms_ok.png"))
        except: pass

        return {"success": True, "need_pin": False, "message": "SMS отправлено. Введите код из SMS."}

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        logger.error(f"Captcha submit error: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        try: browser.stop()
        except: pass
        _login_sessions.pop(user_id, None)
        raise HTTPException(status_code=500, detail="Ошибка при отправке капчи")


@app.post("/api/auth/verify")
async def auth_verify(req: AuthCodeRequest):
    """Start SMS code verification in background. Returns job_id immediately.
    Poll GET /api/auth/verify/status/{job_id} for progress."""
    import asyncio
    import uuid
    import time as _time

    user_id = req.user_id
    entry = _login_sessions.get(user_id)
    if not entry:
        raise HTTPException(status_code=400, detail="Сессия истекла. Начните заново.")

    # Guard against duplicate calls — if already verified, return cached result
    if entry.get("_verified"):
        logger.info(f"Duplicate verify call for {user_id} — returning cached success")
        return entry["_verified"]

    # If another verify is already in-progress, return existing job_id
    if entry.get("_verify_in_progress") and entry.get("_verify_job_id"):
        logger.info(f"Verify already in-progress for {user_id} — returning existing job_id")
        return {"success": True, "job_id": entry["_verify_job_id"], "message": "Верификация уже выполняется."}

    code = req.code.strip()
    if not code.isdigit() or not (4 <= len(code) <= 8):
        raise HTTPException(status_code=400, detail="Некорректный код")

    # Generate job ID and start background task
    job_id = str(uuid.uuid4())[:8]
    now = _time.time()
    _verify_jobs[job_id] = {
        "status": "starting",
        "message": "Начинаем проверку кода...",
        "result": None,
        "user_id": user_id,
        "created_at": now,
    }

    # Mark as in-progress
    entry["_verify_in_progress"] = True
    entry["_verify_job_id"] = job_id

    # Evict old verify jobs
    stale = [k for k, v in _verify_jobs.items() if now - v.get("created_at", 0) > _VERIFY_JOB_TTL]
    for k in stale:
        _verify_jobs.pop(k, None)

    asyncio.create_task(_run_verify_job(job_id, user_id, code))
    return {"success": True, "job_id": job_id, "message": "Проверяем код..."}


@app.get("/api/auth/verify/status/{job_id}")
async def auth_verify_status(job_id: str):
    """Poll verify job progress. Returns current status and message."""
    job = _verify_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "status": job["status"],
        "message": job["message"],
        "result": job.get("result"),
    }


async def _run_verify_job(job_id: str, user_id: str, code: str):
    """Background task: type SMS code into Chrome, wait for redirect, extract cookies.
    Updates _verify_jobs[job_id] with progress."""
    import asyncio

    def _update(status: str, message: str):
        _verify_jobs[job_id]["status"] = status
        _verify_jobs[job_id]["message"] = message

    entry = _login_sessions.get(user_id)
    if not entry:
        _update("error", "Сессия истекла. Начните заново.")
        _verify_jobs[job_id]["result"] = {"success": False, "error": "session_expired"}
        return

    browser = entry["browser"]
    tab = entry["tab"]
    try:
        _login_succeeded = False
        _found_error = False
        _verify_ss = None

        _update("checking_session", "Проверяем сессию браузера...")

        # Early check: is Chrome process still alive?
        try:
            await tab.evaluate("1+1")
        except (ConnectionRefusedError, OSError) as _dead_err:
            logger.error(f"Chrome process dead for {user_id}: {_dead_err}")
            _login_sessions.pop(user_id, None)
            _update("error", "Сессия браузера истекла. Нажмите 'Изменить номер' и начните заново.")
            _verify_jobs[job_id]["result"] = {"success": False, "error": "session_expired"}
            return
        except Exception:
            pass  # CDP context stale but Chrome may still be alive — continue

        for _attempt in range(3):
            if _login_succeeded or _found_error:
                break  # Don't retry if we already have a result
            try:
                # First check if the current tab's context is still alive
                try:
                    await tab.evaluate("1+1")
                except Exception as _ctx_err:
                    logger.warning(f"Attempt {_attempt+1}: CDP context dead ({_ctx_err}), refreshing tab from browser targets")
                    try:
                        targets = browser.targets
                        if targets:
                            tab = targets[0]
                            entry["tab"] = tab
                            logger.info(f"Attempt {_attempt+1}: Got fresh tab target, waiting for page to stabilize")
                            await asyncio.sleep(3)
                        else:
                            logger.warning(f"Attempt {_attempt+1}: No browser targets found")
                            await asyncio.sleep(2)
                            continue
                    except Exception as _target_err:
                        logger.warning(f"Attempt {_attempt+1}: Failed to get targets: {_target_err}")
                        await asyncio.sleep(2)
                        continue

                _update("typing_code", "Вводим код...")

                sms_input = await tab.find('input[name="SMS"]', best_match=True, timeout=5)
                if sms_input:
                    import nodriver.cdp.input_ as cdp_input
                    logger.info(f"SMS input found on attempt {_attempt+1}")

                    # Close any popup/modal first
                    await safe_evaluate(tab, """
                        var closeBtn = document.querySelector('.VV_Modal__Close, .modal-close, [class*="close"]');
                        if (closeBtn) closeBtn.click();
                        var overlay = document.querySelector('.VV_Modal__Overlay, .modal-overlay, [class*="overlay"]');
                        if (overlay) overlay.click();
                    """)
                    await asyncio.sleep(0.5)

                    # Focus and clear the SMS input
                    await safe_evaluate(tab, """
                        var inp = document.querySelector('input[name="SMS"]');
                        if (inp) { inp.focus(); inp.click(); inp.value = ''; }
                    """)
                    await asyncio.sleep(0.3)

                    # Type using CDP keyDown/keyUp
                    for digit in code:
                        await tab.send(cdp_input.dispatch_key_event(
                            type_='keyDown', key=digit, text=digit,
                            code=f'Digit{digit}',
                            windows_virtual_key_code=ord(digit),
                            native_virtual_key_code=ord(digit),
                        ))
                        await asyncio.sleep(0.05)
                        await tab.send(cdp_input.dispatch_key_event(
                            type_='keyUp', key=digit,
                            code=f'Digit{digit}',
                            windows_virtual_key_code=ord(digit),
                            native_virtual_key_code=ord(digit),
                        ))
                        await asyncio.sleep(0.15)
                    await asyncio.sleep(0.3)

                    # Also set via JS as backup for React state
                    await safe_evaluate(tab, f"""
                        (function() {{
                            var inp = document.querySelector('input[name="SMS"]');
                            if (!inp) return;
                            var ns = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                            ns.call(inp, '{code}');
                            var t = inp._valueTracker; if (t) t.setValue('');
                            inp.dispatchEvent(new Event('input', {{bubbles:true}}));
                            inp.dispatchEvent(new Event('change', {{bubbles:true}}));
                        }})()
                    """)
                    await asyncio.sleep(0.3)

                    _val = await safe_evaluate(tab, "document.querySelector('input[name=\"SMS\"]')?.value || 'EMPTY'")
                    logger.info(f"SMS input value: {_val}")

                    # Pre-submit screenshot
                    _presub = os.path.join(DATA_DIR, f"verify_presubmit_{user_id}.png")
                    try:
                        await tab.save_screenshot(_presub)
                        logger.info(f"Pre-submit screenshot: {_presub}")
                    except:
                        pass

                    _update("submitting", "Отправляем код...")

                    # Click submit - force-enable if disabled, via JS
                    _btn_state = await safe_evaluate(tab, """
                        (function() {
                            var btns = document.querySelectorAll('button');
                            for (var i = 0; i < btns.length; i++) {
                                var t = btns[i].textContent.trim();
                                if (t.indexOf('Войти') > -1 || t.indexOf('Подтвердить') > -1) {
                                    if (btns[i].disabled) {
                                        btns[i].disabled = false;
                                        btns[i].removeAttribute('disabled');
                                    }
                                    btns[i].click();
                                    return 'clicked:' + t;
                                }
                            }
                            return 'no button';
                        })()
                    """)
                    logger.info(f"Submit button: {_btn_state}")

                    _update("waiting_redirect", "Проверяем код...")

                    # Poll for error/success for 12 seconds
                    _verify_ss = os.path.join(DATA_DIR, f"verify_result_{user_id}.png")
                    for _poll in range(12):
                        await asyncio.sleep(1)
                        _pt = await safe_evaluate(tab, "document.body.innerText") or ""
                        _ptl = _pt.lower() if isinstance(_pt, str) else ""

                        if 'неверный' in _ptl or 'неверн' in _ptl:
                            logger.info(f"Wrong code on poll {_poll+1}")
                            try:
                                await tab.save_screenshot(_verify_ss)
                            except:
                                pass
                            _found_error = True
                            break

                        _url = await safe_evaluate(tab, "window.location.href") or ""
                        if '/personal/' in str(_url) and 'auth' not in str(_url).lower():
                            logger.info(f"Success redirect on poll {_poll+1}")
                            _login_succeeded = True
                            break

                        if _poll == 3:
                            try:
                                await tab.save_screenshot(_verify_ss)
                            except:
                                pass

                    if not _found_error:
                        try:
                            await tab.save_screenshot(_verify_ss)
                        except:
                            pass

                    if _found_error:
                        try:
                            browser.stop()
                        except:
                            pass
                        _login_sessions.pop(user_id, None)
                        _update("done", "Введён неверный код")
                        _verify_jobs[job_id]["result"] = {"success": False, "error": "wrong_code", "message": "Введён неверный код"}
                        return

                else:
                    logger.error(f"SMS input not found on attempt {_attempt+1}")
                    if _attempt >= 2:
                        _update("error", "Не найдено поле ввода SMS. Начните заново.")
                        _verify_jobs[job_id]["result"] = {"success": False, "error": "sms_input_not_found"}
                        return
                    await asyncio.sleep(2)
                    continue

            except Exception as _sms_err:
                logger.warning(f"SMS attempt {_attempt+1} failed: {_sms_err}")
                if _attempt >= 2:
                    err_str = str(_sms_err)
                    if 'Errno 111' in err_str or 'Connect call failed' in err_str or 'ConnectionRefused' in err_str:
                        _update("error", "Сессия браузера истекла. Нажмите 'Изменить номер' и начните заново.")
                        _verify_jobs[job_id]["result"] = {"success": False, "error": "session_expired"}
                    else:
                        _update("error", "Не удалось ввести код. Попробуйте ещё раз.")
                        _verify_jobs[job_id]["result"] = {"success": False, "error": "typing_failed"}
                    return
                await asyncio.sleep(2)

        _update("extracting_cookies", "Сохраняем авторизацию...")

        # Wait 5s for VkusVill page to fully reload and set cookies after redirect.
        await asyncio.sleep(5)
        logger.info("Waited 5s for page to settle, refreshing tab before cookie extraction...")

        # After VkusVill's success redirect, the old tab CDP target often dies.
        try:
            fresh_targets = browser.targets
            if fresh_targets:
                tab = fresh_targets[0]
                entry["tab"] = tab
                _ping = await asyncio.wait_for(tab.evaluate("1+1"), timeout=3)
                logger.info(f"Fresh tab OK (ping={_ping}), extracting cookies...")
            else:
                logger.warning("No browser targets found for cookie extraction")
        except Exception as _tab_err:
            logger.warning(f"Tab refresh failed: {_tab_err}")

        # Cookie extraction
        cdp_cookies = []
        js_parsed = []
        try:
            cdp_cookies = await asyncio.wait_for(browser.cookies.get_all(), timeout=10)
            logger.info(f"browser.cookies.get_all(): {len(cdp_cookies)} cookies")
        except Exception as _e1:
            logger.warning(f"browser.cookies failed: {type(_e1).__name__}: {_e1}")

        # JS document.cookie fallback
        if not cdp_cookies:
            try:
                js_cookies_str = await asyncio.wait_for(
                    tab.evaluate("document.cookie"),
                    timeout=5
                )
                if js_cookies_str and isinstance(js_cookies_str, str) and len(js_cookies_str) > 5:
                    logger.info(f"JS document.cookie: {len(js_cookies_str)} chars")
                    from http.cookies import SimpleCookie
                    sc = SimpleCookie()
                    sc.load(js_cookies_str)
                    js_parsed = [
                        {"name": k, "value": v.value, "domain": ".vkusvill.ru", "path": "/",
                         "secure": False, "httpOnly": False, "expiry": None}
                        for k, v in sc.items()
                    ]
                    logger.info(f"JS parsed: {len(js_parsed)} cookies")
            except Exception as _e2:
                logger.warning(f"JS document.cookie failed: {_e2}")

        # Build cookies_list
        if cdp_cookies:
            cookies_list = []
            for c in cdp_cookies:
                if isinstance(c, dict):
                    cookies_list.append({
                        "name": c.get("name", ""),
                        "value": c.get("value", ""),
                        "domain": c.get("domain", ""),
                        "path": c.get("path", "/"),
                        "secure": c.get("secure", False),
                        "httpOnly": c.get("httpOnly", False),
                        "expiry": int(c["expires"]) if c.get("expires") and c["expires"] > 0 else None,
                    })
                else:
                    cookies_list.append({
                        "name": c.name,
                        "value": c.value,
                        "domain": c.domain,
                        "path": c.path,
                        "secure": c.secure,
                        "httpOnly": getattr(c, "http_only", False),
                        "expiry": int(c.expires) if getattr(c, "expires", None) else None,
                    })
        elif js_parsed:
            cookies_list = js_parsed
        else:
            cookies_list = []

        # Verify login actually succeeded before saving cookies
        cookie_map = {c["name"]: c["value"] for c in cookies_list}
        is_authenticated = cookie_map.get("UF_USER_AUTH") == "Y"

        if not is_authenticated and not _login_succeeded:
            logger.warning(f"Login failed for {entry.get('phone', user_id)}: UF_USER_AUTH={cookie_map.get('UF_USER_AUTH', 'missing')} — NOT saving cookies")
            _update("done", "Не удалось подтвердить вход.")
            _verify_jobs[job_id]["result"] = {"success": False, "message": "Не удалось подтвердить вход. VkusVill не принял код — попробуйте ещё раз."}
            return
        if not is_authenticated and _login_succeeded:
            logger.info(f"VkusVill redirected (login OK) but cookies incomplete for {entry.get('phone', user_id)}")

        session_sessid = None
        session_user_id = None
        try:
            page_html = await asyncio.wait_for(
                tab.evaluate("document.documentElement.outerHTML"),
                timeout=5
            )
            if isinstance(page_html, str):
                sessid_match = re.search(r"name=['\"]sessid['\"].*?value=['\"]([^'\"]+)['\"]", page_html)
                if sessid_match:
                    session_sessid = sessid_match.group(1)

                user_id_match = re.search(r'id=["\']lk-user-id["\'].*?value=["\'](\d+)["\']', page_html)
                if not user_id_match:
                    user_id_match = re.search(r'"USER_ID"\s*:\s*"(\d+)"', page_html)
                if user_id_match:
                    session_user_id = int(user_id_match.group(1))
        except Exception as meta_err:
            logger.warning(f"Could not extract cart session metadata during cookie save: {meta_err}")

        cookie_payload = {
            "cookies": cookies_list,
            "sessid": session_sessid,
            "user_id": session_user_id,
            "sessid_ts": _time.time() if session_sessid else None,
            "saved_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        }

        # Save cookies by PHONE
        phone_10 = entry.get("phone", "")
        if phone_10:
            cookies_path = _phone_cookies_path(phone_10)
            if entry.get("force_sms"):
                bak = cookies_path + ".bak"
                if os.path.exists(bak):
                    os.remove(bak)
            os.makedirs(os.path.dirname(cookies_path), exist_ok=True)
            with open(cookies_path, 'w', encoding='utf-8') as f:
                json.dump(cookie_payload, f, ensure_ascii=False, indent=2)
            _save_user_phone_mapping(user_id, phone_10)
            logger.info(f"Saved {len(cookies_list)} cookies for phone {phone_10} (UF_USER_AUTH=Y)")
        else:
            cookies_path = get_user_cookies_path(int(user_id) if user_id.isdigit() else user_id)
            os.makedirs(os.path.dirname(cookies_path), exist_ok=True)
            with open(cookies_path, 'w', encoding='utf-8') as f:
                json.dump(cookie_payload, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved {len(cookies_list)} cookies for user {user_id} (UF_USER_AUTH=Y)")

        _result = {
            "success": True,
            "need_set_pin": bool(phone_10),
            "phone": phone_10,
            "message": "Авторизация успешна. Установите PIN.",
            "profile_dir": entry.get("profile_dir"),
        }
        entry["_verified"] = _result
        _update("done", "Авторизация успешна!")
        _verify_jobs[job_id]["result"] = _result

    except Exception as e:
        import traceback
        logger.error(f"Verify job error: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        _update("error", "Ошибка при проверке кода. Попробуйте ещё раз.")
        _verify_jobs[job_id]["result"] = {"success": False, "error": "internal_error"}
    finally:
        try:
            browser.stop()
        except Exception:
            pass
        _entry = _login_sessions.pop(user_id, None)
        if _entry and _entry.get("proc"):
            try:
                _entry["proc"].kill()
            except Exception:
                pass


# ─── Cart Endpoints ───────────────────────────────────────────────────────────

_CART_PENDING_DEDUPE_WINDOW_SECONDS = 5.0
_CART_PENDING_ATTEMPT_TTL_SECONDS = 30.0
_cart_add_attempts: dict[str, dict] = {}
_cart_add_attempt_index: dict[tuple[str, int], str] = {}
# v1.20 Phase 65 UX-03: client_request_id -> attempt_id secondary index.
# Same client_request_id always routes to the same attempt (prevents a
# retry from firing a second basket_add.php when the first one is still
# in flight). Pruned in _prune_cart_add_attempts alongside the primary
# (user_id, product_id) index. Guarded by _cart_add_attempts_lock.
_cart_add_attempt_by_client_id: dict[str, str] = {}
_cart_add_attempts_lock = threading.Lock()


def _resolve_cart_cookies_path(user_id: str) -> str:
    phone = _get_phone_for_user(str(user_id))
    if phone:
        return _phone_cookies_path(phone)
    return get_user_cookies_path(int(user_id) if user_id.isdigit() else user_id)


def _prune_cart_add_attempts(now: float | None = None):
    now = now or _time.time()
    expired_attempt_ids = [
        attempt_id
        for attempt_id, attempt in _cart_add_attempts.items()
        if attempt.get("expires_at", 0) <= now
    ]
    for attempt_id in expired_attempt_ids:
        attempt = _cart_add_attempts.pop(attempt_id, None)
        if not attempt:
            continue
        key = (str(attempt.get("user_id")), int(attempt.get("product_id", 0)))
        if _cart_add_attempt_index.get(key) == attempt_id:
            _cart_add_attempt_index.pop(key, None)
        # v1.20 Phase 65 UX-03: drop client_request_id index when the
        # underlying attempt expires so a later retry with the same
        # client_request_id does not latch onto a stale attempt_id.
        cri = attempt.get("client_request_id")
        if cri and _cart_add_attempt_by_client_id.get(cri) == attempt_id:
            _cart_add_attempt_by_client_id.pop(cri, None)


def _log_cart_attempt_event(event: str, attempt: dict):
    logger.info(
        "[CART-ATTEMPT] %s attempt=%s user=%s product=%s status=%s source=%s duration_ms=%s error=%s",
        event,
        attempt.get("attempt_id"),
        attempt.get("user_id"),
        attempt.get("product_id"),
        attempt.get("status"),
        attempt.get("source"),
        attempt.get("duration_ms"),
        attempt.get("last_error"),
    )


def _serialize_cart_add_attempt(attempt: dict) -> dict:
    now = _time.time()
    return {
        "attempt_id": attempt["attempt_id"],
        "status": attempt["status"],
        "final_status": attempt.get("final_status", attempt["status"]),
        "pending": attempt["status"] == "pending",
        "product_id": attempt["product_id"],
        "user_id": attempt["user_id"],
        "cart_items": attempt.get("cart_items"),
        "cart_total": attempt.get("cart_total"),
        "source": attempt.get("source"),
        "last_error": attempt.get("last_error"),
        "started_at": attempt.get("started_at"),
        "resolved_at": attempt.get("resolved_at"),
        "duration_ms": attempt.get("duration_ms"),
        "expires_in_ms": max(0, int((attempt.get("expires_at", now) - now) * 1000)),
    }


def _get_recent_cart_attempts(limit: int = 8) -> list[dict]:
    now = _time.time()
    with _cart_add_attempts_lock:
        _prune_cart_add_attempts(now)
        attempts = list(_cart_add_attempts.values())

    attempts.sort(key=lambda attempt: attempt.get("resolved_at") or attempt.get("started_at") or 0, reverse=True)
    return [_serialize_cart_add_attempt(attempt) for attempt in attempts[:limit]]


def _build_cart_diagnostics() -> dict:
    recent_attempts = _get_recent_cart_attempts()
    pending_attempts = [attempt for attempt in recent_attempts if attempt.get("status") == "pending"]
    resolved_attempts = [attempt for attempt in recent_attempts if attempt.get("resolved_at")]
    return {
        "recentAttempts": recent_attempts,
        "pendingCount": len(pending_attempts),
        "lastResolvedAt": resolved_attempts[0]["resolved_at"] if resolved_attempts else None,
    }


def _get_or_create_pending_cart_attempt(user_id: str, product_id: int, client_request_id: str | None = None) -> tuple[dict, bool]:
    now = _time.time()
    with _cart_add_attempts_lock:
        _prune_cart_add_attempts(now)
        # v1.20 Phase 65 UX-03: client_request_id wins over the
        # (user_id, product_id) dedupe. Same client_request_id must route
        # to the same attempt even across retries, different products, or
        # products that missed the 5 s pair dedupe window. Gate runs FIRST
        # so the pair-based dedupe never clobbers an idempotent retry.
        if client_request_id:
            existing_by_cri = _cart_add_attempt_by_client_id.get(client_request_id)
            if existing_by_cri:
                existing = _cart_add_attempts.get(existing_by_cri)
                if existing:
                    existing["source"] = "client_request_id_dedupe"
                    return existing.copy(), False
                # Stale pointer — drop and fall through to the next gate.
                _cart_add_attempt_by_client_id.pop(client_request_id, None)

        key = (str(user_id), int(product_id))
        existing_id = _cart_add_attempt_index.get(key)
        if existing_id:
            existing = _cart_add_attempts.get(existing_id)
            if existing and existing.get("status") == "pending" and now - existing.get("created_at", now) <= _CART_PENDING_DEDUPE_WINDOW_SECONDS:
                existing["source"] = "dedupe_reuse"
                existing["client_request_id"] = client_request_id or existing.get("client_request_id")
                # Register the client_request_id -> attempt_id mapping so
                # a subsequent retry with this same client_request_id hits
                # the new gate above instead of falling through again.
                if client_request_id:
                    _cart_add_attempt_by_client_id[client_request_id] = existing_id
                return existing.copy(), False

        attempt_id = uuid.uuid4().hex
        attempt = {
            "attempt_id": attempt_id,
            "user_id": str(user_id),
            "product_id": int(product_id),
            "status": "pending",
            "created_at": now,
            "started_at": now,
            "expires_at": now + _CART_PENDING_ATTEMPT_TTL_SECONDS,
            "last_error": "pending_timeout",
            "client_request_id": client_request_id,
            "source": "cart_add_timeout",
            "cart_items": None,
            "cart_total": None,
            "resolved_at": None,
            "duration_ms": None,
            "final_status": "pending",
        }
        _cart_add_attempts[attempt_id] = attempt
        _cart_add_attempt_index[key] = attempt_id
        if client_request_id:
            _cart_add_attempt_by_client_id[client_request_id] = attempt_id
        _log_cart_attempt_event("created", attempt)
        return attempt.copy(), True


def _update_cart_add_attempt(attempt_id: str, **fields) -> dict | None:
    with _cart_add_attempts_lock:
        attempt = _cart_add_attempts.get(attempt_id)
        if not attempt:
            return None
        previous_status = attempt.get("status")
        attempt.update(fields)
        if attempt.get("status") != "pending":
            resolved_at = fields.get("resolved_at", _time.time())
            attempt["resolved_at"] = resolved_at
            started_at = attempt.get("started_at") or attempt.get("created_at") or resolved_at
            attempt["duration_ms"] = max(0, int((resolved_at - started_at) * 1000))
            attempt["final_status"] = attempt.get("status")
        if attempt.get("status") != "pending":
            key = (str(attempt.get("user_id")), int(attempt.get("product_id", 0)))
            if _cart_add_attempt_index.get(key) == attempt_id:
                _cart_add_attempt_index.pop(key, None)
        if fields or previous_status != attempt.get("status"):
            event = "resolved" if attempt.get("status") != "pending" else "updated"
            _log_cart_attempt_event(event, attempt)
        return attempt.copy()


def _mark_cart_attempt_expired(attempt_id: str) -> dict | None:
    return _update_cart_add_attempt(
        attempt_id,
        status="expired",
        source="attempt_expired",
        last_error="pending_timeout",
    )

# ─── PIN Auth Endpoints ───────────────────────────────────────────────────────

@app.post("/api/auth/verify-pin")
def auth_verify_pin(req: AuthPinRequest):
    """Verify PIN for quick re-login (no browser needed!)."""
    phone = _normalize_phone(req.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="Некорректный формат телефона")

    pin_data = _load_pin_data(phone)
    if not pin_data:
        raise HTTPException(status_code=404, detail="PIN не найден. Войдите через SMS.")

    # Check lockout
    if pin_data.get("locked_until", 0) > _time.time():
        remaining = int(pin_data["locked_until"] - _time.time())
        raise HTTPException(status_code=429, detail=f"Слишком много попыток. Подождите {remaining} сек.")

    # Verify PIN — R2-6: Try salted hash first, then unsalted for backward compat
    salted_hash = hashlib.sha256((req.pin + phone).encode()).hexdigest()
    unsalted_hash = hashlib.sha256(req.pin.encode()).hexdigest()
    pin_matches = (salted_hash == pin_data["pin_hash"] or unsalted_hash == pin_data["pin_hash"])
    if not pin_matches:
        # Increment attempts
        pin_data["attempts"] = pin_data.get("attempts", 0) + 1
        remaining = 3 - pin_data["attempts"]
        if remaining <= 0:
            # Lock for 5 minutes
            pin_data["locked_until"] = _time.time() + 300
            pin_data["attempts"] = 0
            p = os.path.join(_phone_auth_dir(phone), "pin.json")
            with open(p, 'w', encoding='utf-8') as f:
                json.dump(pin_data, f, indent=2)
            raise HTTPException(status_code=429, detail="PIN заблокирован на 5 минут. Попробуйте позже или войдите через SMS.")
        # Save attempts
        p = os.path.join(_phone_auth_dir(phone), "pin.json")
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(pin_data, f, indent=2)
        raise HTTPException(status_code=401, detail=f"Неверный PIN. Осталось {remaining} {'попытка' if remaining == 1 else 'попытки'}")

    # PIN correct — reset attempts
    pin_data["attempts"] = 0
    pin_data["locked_until"] = 0
    p = os.path.join(_phone_auth_dir(phone), "pin.json")
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(pin_data, f, indent=2)

    # Check cookies exist
    cp = _phone_cookies_path(phone)
    if not os.path.exists(cp):
        # Try .bak
        bak = cp + ".bak"
        if os.path.exists(bak):
            os.rename(bak, cp)
        else:
            raise HTTPException(status_code=404, detail="Cookies не найдены. Войдите через SMS.")

    # Upgrade raw cookie list to dict format with sessid/user_id metadata (BUG-PIN-META)
    try:
        with open(cp, 'r', encoding='utf-8') as f:
            cookie_data = json.load(f)
        if isinstance(cookie_data, list):
            logger.info(f"[PIN-AUTH] Upgrading raw cookie list to dict format for {phone}")
            cart = VkusVillCart(cookies_path=cp, proxy_manager=_proxy_manager)
            try:
                cart._ensure_session()
                cart._extract_session_params()
            except Exception as e:
                logger.warning(f"[PIN-AUTH] Warmup failed for {phone}: {e}")
            upgraded = {
                "cookies": cookie_data,
                "sessid": cart.sessid or "",
                "user_id": cart.user_id or 0,
                "sessid_ts": _time.time() if cart.sessid else None,
                "saved_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
            }
            with open(cp, 'w', encoding='utf-8') as f:
                json.dump(upgraded, f, ensure_ascii=False, indent=2)
            logger.info(f"[PIN-AUTH] Upgraded cookies for {phone} (sessid={'present' if cart.sessid else 'MISSING'})")
    except Exception as e:
        logger.warning(f"[PIN-AUTH] Cookie upgrade failed for {phone}: {e}")

    # Save user→phone mapping
    _save_user_phone_mapping(req.user_id, phone)
    return {"success": True, "message": "Авторизация успешна"}


@app.post("/api/auth/set-pin")
def auth_set_pin(req: AuthSetPinRequest):
    """Set a 4-digit PIN after first SMS login."""
    phone = _normalize_phone(req.phone)
    if not phone:
        raise HTTPException(status_code=400, detail="Некорректный формат телефона")

    if not req.pin or len(req.pin) != 4 or not req.pin.isdigit():
        raise HTTPException(status_code=400, detail="PIN должен быть 4 цифры")

    _save_pin_data(phone, req.pin, req.user_id)
    _save_user_phone_mapping(req.user_id, phone)
    return {"success": True, "message": "PIN установлен"}


class TransferMappingRequest(BaseModel):
    from_user_id: str
    to_user_id: str

@app.post("/api/auth/transfer-mapping")
def auth_transfer_mapping(req: TransferMappingRequest):
    """BUG-A fix: Copy user→phone mapping from guest to linked Telegram ID.
    Called during account linking so auth persists after page reload."""
    phone = _get_phone_for_user(req.from_user_id)
    if phone:
        _save_user_phone_mapping(req.to_user_id, phone)
        return {"success": True, "message": "Mapping transferred"}
    return {"success": False, "message": "No mapping found for source user"}


@app.post("/api/auth/logout")
def auth_logout(req: AuthLogoutRequest):
    """Logout: rename cookies to .bak (preserving for PIN re-login).
    NOTE (R2-10): .bak file allows quick re-auth via PIN without new SMS.
    If you need true session revocation, delete the .bak file too."""
    phone = _get_phone_for_user(req.user_id)
    if phone:
        cp = _phone_cookies_path(phone)
        bak = cp + ".bak"
        if os.path.exists(cp):
            if os.path.exists(bak):
                try:
                    os.remove(bak)
                except Exception:
                    pass
            try:
                os.rename(cp, bak)
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Logout rename error: {e}")
    return {"success": True, "message": "Вы вышли из аккаунта"}


# ─── Cart Endpoints ───────────────────────────────────────────────────────────

# v1.20 Phase 66 OBS-05: hot-path observability helpers
def _read_sessid_age_seconds(user_id: str) -> int | None:
    """Peek sessid_ts from cookies.json without touching VkusVillCart.

    Returns int seconds (>= 0) since the sessid was last extracted, or None
    when the cookies file is missing / malformed / has no sessid_ts field.
    Non-blocking + swallows exceptions per 66-CONTEXT.md D3.
    """
    try:
        cookies_path = _resolve_cart_cookies_path(user_id)
        with open(cookies_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            ts = data.get("sessid_ts")
            if ts:
                return max(0, int(_time.time() - float(ts)))
    except Exception:
        pass
    return None


def _warmup_hit_for_user(user_id: str) -> bool:
    """True if this user's last warmup (success or failure) was within
    _CART_EVENT_WARMUP_FRESHNESS_S (300 s) per 66-CONTEXT.md D1."""
    try:
        from keepalive import warmup as _kw
        uid_hash = _kw.hash_user_id(str(user_id))
        with _kw._STATE_LOCK:
            last = _kw._LAST_WARMUP_AT.get(uid_hash)
        if last is None:
            return False
        return (_time.monotonic() - last) <= _CART_EVENT_WARMUP_FRESHNESS_S
    except Exception:
        return False


def _has_concurrent_recalc(user_id: str) -> bool:
    """True if another pending cart-add attempt exists for this user with
    started_at within _CART_EVENT_CONCURRENT_RECALC_WINDOW_S (12 s) —
    matches PERF-06 cache TTL per 66-CONTEXT.md D2."""
    try:
        now = _time.time()
        cutoff = now - _CART_EVENT_CONCURRENT_RECALC_WINDOW_S
        with _cart_add_attempts_lock:
            for att in _cart_add_attempts.values():
                if (
                    str(att.get("user_id")) == str(user_id)
                    and att.get("status") == "pending"
                    and att.get("started_at", 0) >= cutoff
                ):
                    return True
    except Exception:
        pass
    return False


def _emit_cart_event(
    user_id: str,
    attempt_id: str | None,
    product_id: int,
    duration_ms: int,
    success: bool,
    error_type: str | None,
    client_request_id: str | None,
    sessid_age_s: int | None,
    warmup_hit: bool,
    concurrent_recalc: bool,
) -> None:
    """Append one JSONL line (11 keys) to data/cart_events.jsonl.

    Best-effort — disk errors are swallowed so the cart-add HTTP response
    is never blocked by observability write failures.
    """
    try:
        from datetime import datetime, timezone
        from keepalive.warmup import hash_user_id
        line = json.dumps(
            {
                "timestamp_iso": datetime.now(timezone.utc).isoformat(),
                "user_id_hash": hash_user_id(str(user_id)),
                "attempt_id": attempt_id,
                "product_id": int(product_id),
                "duration_ms": int(duration_ms),
                "success": bool(success),
                "error_type": error_type,
                "client_request_id": client_request_id,
                "sessid_age_s": sessid_age_s,
                "warmup_hit": bool(warmup_hit),
                "concurrent_recalc": bool(concurrent_recalc),
            },
            ensure_ascii=False,
        )
        os.makedirs(os.path.dirname(_CART_EVENTS_PATH), exist_ok=True)
        with open(_CART_EVENTS_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        logger.debug("cart_events emit failed", exc_info=False)


@app.post("/api/cart/add")
def cart_add_endpoint(req: CartAddRequest, request: Request):
    """Add a product to the user's VkusVill cart."""
    import time as _time
    t0 = _time.monotonic()
    logger.info(f"[CART-ADD] START | user={req.user_id} product={req.product_id} price_type={req.price_type} is_green={req.is_green} allow_pending={req.allow_pending} client_req={req.client_request_id}")
    _validate_user_header(request, str(req.user_id))
    # v1.20 OBS-05: snapshot hot-path state ONCE per request so every
    # terminal branch emits the same observed context.
    _obs_sessid_age_s = _read_sessid_age_seconds(req.user_id)
    _obs_warmup_hit = _warmup_hit_for_user(req.user_id)
    _obs_concurrent_recalc = _has_concurrent_recalc(req.user_id)
    if req.allow_pending:
        pending_attempt, should_call_upstream = _get_or_create_pending_cart_attempt(
            req.user_id,
            req.product_id,
            req.client_request_id,
        )
        if not should_call_upstream:
            logger.info(f"[CART-ADD] DEDUPE HIT | user={req.user_id} product={req.product_id} attempt={pending_attempt.get('attempt_id')} | {(_time.monotonic()-t0)*1000:.0f}ms")
            _emit_cart_event(
                user_id=req.user_id,
                attempt_id=pending_attempt.get("attempt_id"),
                product_id=req.product_id,
                duration_ms=int((_time.monotonic() - t0) * 1000),
                success=False,
                error_type="dedupe_reuse",
                client_request_id=req.client_request_id,
                sessid_age_s=_obs_sessid_age_s,
                warmup_hit=_obs_warmup_hit,
                concurrent_recalc=_obs_concurrent_recalc,
            )
            return Response(
                content=json.dumps(_serialize_cart_add_attempt(pending_attempt), ensure_ascii=False),
                status_code=202,
                media_type="application/json",
            )

    cookies_path = _resolve_cart_cookies_path(req.user_id)
    if not os.path.exists(cookies_path):
        logger.warning(f"[CART-ADD] NO COOKIES | user={req.user_id} | {(_time.monotonic()-t0)*1000:.0f}ms")
        _emit_cart_event(
            user_id=req.user_id,
            attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
            product_id=req.product_id,
            duration_ms=int((_time.monotonic() - t0) * 1000),
            success=False,
            error_type="no_cookies",
            client_request_id=req.client_request_id,
            sessid_age_s=_obs_sessid_age_s,
            warmup_hit=_obs_warmup_hit,
            concurrent_recalc=_obs_concurrent_recalc,
        )
        raise HTTPException(status_code=401, detail="Вы не авторизованы. Войдите в аккаунт.")

    try:
        t_cart_init = _time.monotonic()
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        logger.info(f"[CART-ADD] CART INIT | user={req.user_id} product={req.product_id} | init={(_time.monotonic()-t_cart_init)*1000:.0f}ms total={(_time.monotonic()-t0)*1000:.0f}ms")
        try:
            t_api = _time.monotonic()
            result = cart.add(product_id=req.product_id, price_type=req.price_type, is_green=req.is_green)
            logger.info(f"[CART-ADD] API DONE | user={req.user_id} product={req.product_id} success={result.get('success')} pending={result.get('pending')} error_type={result.get('error_type')} | api={(_time.monotonic()-t_api)*1000:.0f}ms total={(_time.monotonic()-t0)*1000:.0f}ms")
        finally:
            cart.close()

        if result.get("success"):
            if req.allow_pending and 'pending_attempt' in locals():
                import time as _monotime_success_fast
                _update_cart_add_attempt(
                    pending_attempt["attempt_id"],
                    status="success",
                    source="cart_add_success",
                    last_error=None,
                    cart_items=result.get("cart_items"),
                    cart_total=result.get("cart_total"),
                    last_known_cart_at_monotonic=_monotime_success_fast.monotonic(),
                )
            logger.info(f"[CART-ADD] SUCCESS | user={req.user_id} product={req.product_id} cart_items={result.get('cart_items')} | {(_time.monotonic()-t0)*1000:.0f}ms")
            _emit_cart_event(
                user_id=req.user_id,
                attempt_id=pending_attempt.get("attempt_id") if (req.allow_pending and "pending_attempt" in locals()) else None,
                product_id=req.product_id,
                duration_ms=int((_time.monotonic() - t0) * 1000),
                success=True,
                error_type=None,
                client_request_id=req.client_request_id,
                sessid_age_s=_obs_sessid_age_s,
                warmup_hit=_obs_warmup_hit,
                concurrent_recalc=_obs_concurrent_recalc,
            )
            return {
                "success": True,
                "cart_items": result.get("cart_items"),
                "cart_total": result.get("cart_total")
            }
        else:
            error = result.get("error", "Unknown API error")
            error_type = (result.get("error_type") or "").lower()
            lowered = str(error).lower()
            if req.allow_pending and (result.get("pending") or error_type == "pending_timeout"):
                _update_cart_add_attempt(
                    pending_attempt["attempt_id"],
                    status="pending",
                    source="cart_add_timeout",
                    last_error=error_type or "pending_timeout",
                )
                logger.info(f"[CART-ADD] PENDING (timeout) | user={req.user_id} product={req.product_id} attempt={pending_attempt.get('attempt_id')} | {(_time.monotonic()-t0)*1000:.0f}ms")
                _emit_cart_event(
                    user_id=req.user_id,
                    attempt_id=pending_attempt["attempt_id"],
                    product_id=req.product_id,
                    duration_ms=int((_time.monotonic() - t0) * 1000),
                    success=False,
                    error_type="pending_timeout",
                    client_request_id=req.client_request_id,
                    sessid_age_s=_obs_sessid_age_s,
                    warmup_hit=_obs_warmup_hit,
                    concurrent_recalc=_obs_concurrent_recalc,
                )
                return Response(
                    content=json.dumps(_serialize_cart_add_attempt(pending_attempt), ensure_ascii=False),
                    status_code=202,
                    media_type="application/json",
                )
            if error_type == "auth_expired":
                logger.warning(f"[CART-ADD] AUTH_EXPIRED 401 | user={req.user_id} product={req.product_id} | {(_time.monotonic()-t0)*1000:.0f}ms")
                _emit_cart_event(
                    user_id=req.user_id,
                    attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
                    product_id=req.product_id,
                    duration_ms=int((_time.monotonic() - t0) * 1000),
                    success=False,
                    error_type="auth_expired",
                    client_request_id=req.client_request_id,
                    sessid_age_s=_obs_sessid_age_s,
                    warmup_hit=_obs_warmup_hit,
                    concurrent_recalc=_obs_concurrent_recalc,
                )
                return JSONResponse(status_code=401, content={"success": False, "error": error, "error_type": "auth_expired"})
            if error_type == "product_gone":
                logger.warning(f"[CART-ADD] PRODUCT_GONE 410 | user={req.user_id} product={req.product_id} | {(_time.monotonic()-t0)*1000:.0f}ms")
                _emit_cart_event(
                    user_id=req.user_id,
                    attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
                    product_id=req.product_id,
                    duration_ms=int((_time.monotonic() - t0) * 1000),
                    success=False,
                    error_type="product_gone",
                    client_request_id=req.client_request_id,
                    sessid_age_s=_obs_sessid_age_s,
                    warmup_hit=_obs_warmup_hit,
                    concurrent_recalc=_obs_concurrent_recalc,
                )
                return JSONResponse(status_code=410, content={"success": False, "error": error, "error_type": "product_gone"})
            if error_type == "timeout" or "timed out" in lowered or "timeout" in lowered:
                logger.warning(f"[CART-ADD] TIMEOUT 504 | user={req.user_id} product={req.product_id} | {(_time.monotonic()-t0)*1000:.0f}ms")
                _emit_cart_event(
                    user_id=req.user_id,
                    attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
                    product_id=req.product_id,
                    duration_ms=int((_time.monotonic() - t0) * 1000),
                    success=False,
                    error_type=error_type or "timeout",
                    client_request_id=req.client_request_id,
                    sessid_age_s=_obs_sessid_age_s,
                    warmup_hit=_obs_warmup_hit,
                    concurrent_recalc=_obs_concurrent_recalc,
                )
                return JSONResponse(status_code=504, content={"success": False, "error": "Cart API timeout", "error_type": error_type or "timeout"})
            if error_type == "transient" or "temporarily unreachable" in lowered or "failed to communicate" in lowered:
                logger.warning(f"[CART-ADD] UNAVAILABLE 502 | user={req.user_id} product={req.product_id} | {(_time.monotonic()-t0)*1000:.0f}ms")
                _emit_cart_event(
                    user_id=req.user_id,
                    attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
                    product_id=req.product_id,
                    duration_ms=int((_time.monotonic() - t0) * 1000),
                    success=False,
                    error_type="transient",
                    client_request_id=req.client_request_id,
                    sessid_age_s=_obs_sessid_age_s,
                    warmup_hit=_obs_warmup_hit,
                    concurrent_recalc=_obs_concurrent_recalc,
                )
                return JSONResponse(status_code=502, content={"success": False, "error": error, "error_type": "transient"})
            if req.allow_pending and 'pending_attempt' in locals():
                _update_cart_add_attempt(
                    pending_attempt["attempt_id"],
                    status="failed",
                    source="cart_add_error",
                    last_error=error,
                )
            logger.warning(f"[CART-ADD] FAILED 400 | user={req.user_id} product={req.product_id} error={error} error_type={error_type} | {(_time.monotonic()-t0)*1000:.0f}ms")
            _emit_cart_event(
                user_id=req.user_id,
                attempt_id=locals().get("pending_attempt", {}).get("attempt_id"),
                product_id=req.product_id,
                duration_ms=int((_time.monotonic() - t0) * 1000),
                success=False,
                error_type=error_type or "api",
                client_request_id=req.client_request_id,
                sessid_age_s=_obs_sessid_age_s,
                warmup_hit=_obs_warmup_hit,
                concurrent_recalc=_obs_concurrent_recalc,
            )
            return JSONResponse(status_code=400, content={"success": False, "error": error, "error_type": error_type or "api"})
    except Exception as e:
        logger.error(f"[CART-ADD] EXCEPTION 500 | user={req.user_id} product={req.product_id} error={e} | {(_time.monotonic()-t0)*1000:.0f}ms")
        _emit_cart_event(
            user_id=req.user_id,
            attempt_id=None,
            product_id=req.product_id,
            duration_ms=int((_time.monotonic() - t0) * 1000),
            success=False,
            error_type="unknown",
            client_request_id=req.client_request_id,
            sessid_age_s=_obs_sessid_age_s,
            warmup_hit=_obs_warmup_hit,
            concurrent_recalc=_obs_concurrent_recalc,
        )
        return JSONResponse(status_code=500, content={"success": False, "error": "Failed to communicate with Cart API", "error_type": "unknown"})


@app.get("/api/cart/add-status/{attempt_id}")
def cart_add_status_endpoint(attempt_id: str, request: Request):
    import time as _t
    t0 = _t.monotonic()
    with _cart_add_attempts_lock:
        _prune_cart_add_attempts()
        attempt = _cart_add_attempts.get(attempt_id)
        if not attempt:
            logger.warning(f"[CART-STATUS] NOT FOUND | attempt={attempt_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
            raise HTTPException(status_code=404, detail="Cart add attempt not found")
        attempt_snapshot = attempt.copy()

    user_id = str(attempt_snapshot["user_id"])
    product_id = attempt_snapshot["product_id"]
    logger.info(f"[CART-STATUS] POLL | attempt={attempt_id} user={user_id} product={product_id} current_status={attempt_snapshot['status']}")
    _validate_user_header(request, user_id)

    if attempt_snapshot["status"] != "pending":
        logger.info(f"[CART-STATUS] ALREADY RESOLVED | attempt={attempt_id} status={attempt_snapshot['status']} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(attempt_snapshot)

    if attempt_snapshot.get("expires_at", 0) <= _time.time():
        expired_attempt = _mark_cart_attempt_expired(attempt_id)
        logger.info(f"[CART-STATUS] EXPIRED | attempt={attempt_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(expired_attempt or attempt_snapshot)

    cookies_path = _resolve_cart_cookies_path(user_id)
    if not os.path.exists(cookies_path):
        failed_attempt = _update_cart_add_attempt(
            attempt_id,
            status="failed",
            source="status_lookup_auth",
            last_error="cookies_missing",
        )
        logger.warning(f"[CART-STATUS] NO COOKIES | attempt={attempt_id} user={user_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(failed_attempt or attempt_snapshot)

    try:
        t_cart = _t.monotonic()
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        try:
            cart_state = cart.get_cart()
            cart_item = cart._find_cart_item(cart_state, attempt_snapshot["product_id"])
        finally:
            cart.close()
        logger.info(f"[CART-STATUS] CART READ | attempt={attempt_id} product={product_id} found={cart_item is not None} items={cart_state.get('items_count')} | read={(_t.monotonic()-t_cart)*1000:.0f}ms total={(_t.monotonic()-t0)*1000:.0f}ms")
    except Exception as exc:
        logger.warning(f"[CART-STATUS] CART READ FAILED | attempt={attempt_id} error={exc} | {(_t.monotonic()-t0)*1000:.0f}ms")
        cart_state = {"success": False, "error": str(exc)}
        cart_item = None

    if cart_state.get("success") and cart_item:
        import time as _monotime_success_status
        success_attempt = _update_cart_add_attempt(
            attempt_id,
            status="success",
            source="status_lookup_cart",
            last_error=None,
            cart_items=cart_state.get("items_count"),
            cart_total=cart_state.get("total_price"),
            last_known_cart_at_monotonic=_monotime_success_status.monotonic(),
        )
        logger.info(f"[CART-STATUS] CONFIRMED IN CART | attempt={attempt_id} product={product_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(success_attempt or attempt_snapshot)

    if cart_state.get("success"):
        failed_attempt = _update_cart_add_attempt(
            attempt_id,
            status="failed",
            source="status_lookup_cart",
            last_error="product_not_found_in_cart",
            cart_items=cart_state.get("items_count"),
            cart_total=cart_state.get("total_price"),
        )
        logger.info(f"[CART-STATUS] NOT IN CART | attempt={attempt_id} product={product_id} items={cart_state.get('items_count')} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(failed_attempt or attempt_snapshot)

    if attempt_snapshot.get("expires_at", 0) <= _time.time():
        expired_attempt = _mark_cart_attempt_expired(attempt_id)
        logger.info(f"[CART-STATUS] EXPIRED (post-read) | attempt={attempt_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
        return _serialize_cart_add_attempt(expired_attempt or attempt_snapshot)

    pending_attempt = _update_cart_add_attempt(
        attempt_id,
        status="pending",
        source="status_lookup_pending",
        last_error=str(cart_state.get("error", "pending_timeout")),
    )
    logger.info(f"[CART-STATUS] STILL PENDING | attempt={attempt_id} error={cart_state.get('error')} | {(_t.monotonic()-t0)*1000:.0f}ms")
    return _serialize_cart_add_attempt(pending_attempt or attempt_snapshot)


@app.get("/api/cart/add-status-by-client-id/{client_request_id}")
def cart_add_status_by_client_id_endpoint(client_request_id: str, request: Request):
    """v1.20 Phase 65 UX-01/UX-03: look up a cart-add attempt by the
    `client_request_id` the miniapp minted when it POSTed `/api/cart/add`.

    When the frontend's 5 s `AbortController` fires before the backend has
    returned the `attempt_id`, the client still has its own
    `client_request_id` and polls THIS endpoint until the attempt resolves.
    Returns the same `_serialize_cart_add_attempt` payload as
    `/api/cart/add-status/{attempt_id}`. 404 when the client_request_id is
    unknown (e.g. attempt not yet created server-side — client retries).
    """
    import time as _t
    t0 = _t.monotonic()
    with _cart_add_attempts_lock:
        _prune_cart_add_attempts()
        attempt_id = _cart_add_attempt_by_client_id.get(client_request_id)
        attempt = _cart_add_attempts.get(attempt_id) if attempt_id else None
        if not attempt:
            logger.warning(f"[CART-STATUS-CRI] NOT FOUND | cri={client_request_id} | {(_t.monotonic()-t0)*1000:.0f}ms")
            raise HTTPException(status_code=404, detail="Cart add attempt not found")
        attempt_snapshot = attempt.copy()

    user_id = str(attempt_snapshot["user_id"])
    product_id = attempt_snapshot["product_id"]
    logger.info(f"[CART-STATUS-CRI] POLL | cri={client_request_id} attempt={attempt_snapshot['attempt_id']} user={user_id} product={product_id} current_status={attempt_snapshot['status']}")
    _validate_user_header(request, user_id)

    # Delegate to the existing status endpoint implementation so polling by
    # client_request_id is functionally equivalent to polling by attempt_id
    # (same expiry handling, same pending->success/failed transitions, same
    # serialization). Keeps /api/cart/add-status/{attempt_id} as the single
    # source of truth for status semantics.
    return cart_add_status_endpoint(attempt_snapshot["attempt_id"], request)


@app.get("/api/cart/items/{user_id}")
def cart_items_endpoint(user_id: str, request: Request):
    """Get current VkusVill cart items for a user."""
    _validate_user_header(request, user_id)
    # v1.20 PERF-04: on-app-open warmup nudge. Non-blocking; the daemon
    # checks anti-spam (<=1/user/15 min) + CART_ADD_ACTIVE flag.
    try:
        NUDGE_QUEUE.put_nowait(hash_user_id(str(user_id)))
    except Exception:
        logger.debug("keepalive nudge (cart_items) dropped", exc_info=False)

    # v1.20 PERF-06: if a cart-add for this user is in-flight or recently
    # succeeded (<12 s), return the cached snapshot instead of firing
    # basket_recalc.php which would fight the same VkusVill row lock on the
    # shared bridge. Falls through to the normal path on miss.
    try:
        from cart.bridge_semaphore import (
            is_pending_cache_fresh as _bridge_is_fresh,
            _emit_event as _bridge_emit,
            _hash_user_id as _bridge_hash,
        )
        import time as _monotime_cache
        with _cart_add_attempts_lock:
            _prune_cart_add_attempts()
            _user_attempts = [
                a for a in _cart_add_attempts.values()
                if str(a.get("user_id")) == str(user_id)
            ]
            _latest = max(
                _user_attempts,
                key=lambda a: a.get("last_known_cart_at_monotonic") or a.get("created_at", 0),
            ) if _user_attempts else None
            _now_mono = _monotime_cache.monotonic()
            _fresh = _bridge_is_fresh(_latest, _now_mono)
        if _fresh and _latest:
            _bridge_emit(
                "cart_items_cache_hit",
                {
                    "user_id_hash": _bridge_hash(user_id),
                    "age_ms": int(
                        (_now_mono - float(_latest["last_known_cart_at_monotonic"])) * 1000
                    ),
                },
            )
            # cart_items in the attempt record is an integer count (from
            # VkusVill totals.Q_ITEMS), not a list. We therefore cannot
            # reconstruct the full items list from the cache — return an
            # empty items list + the count. This is a deliberate tradeoff:
            # during the 12 s window right after a cart-add, the frontend
            # already has the authoritative count/total from the cart-add
            # response, and we avoid re-fetching basket_recalc.php on the
            # contended bridge.
            _cart_items_val = _latest.get("cart_items")
            if isinstance(_cart_items_val, list):
                _items_out = _cart_items_val
                _items_count_out = len(_cart_items_val)
            else:
                _items_out = []
                _items_count_out = _cart_items_val or 0
            return {
                "items_count": _items_count_out,
                "total_price": _latest.get("cart_total") or 0,
                "items": _items_out,
                "from_cache": True,
            }
        else:
            if not _latest:
                _reason = "no_record"
            elif _latest.get("last_known_cart_at_monotonic") is None:
                _reason = "no_snapshot"
            else:
                _reason = "stale"
            _bridge_emit(
                "cart_items_cache_miss",
                {"user_id_hash": _bridge_hash(user_id), "reason": _reason},
            )
    except Exception:
        logger.debug("cart_items cache-check failed; falling through", exc_info=False)

    cookies_path = _resolve_cart_cookies_path(user_id)
    if not os.path.exists(cookies_path):
        raise HTTPException(status_code=401, detail="Не авторизованы")

    if _vkusvill_backoff_active():
        return _fallback_cart_items("VkusVill temporarily unreachable")

    try:
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        try:
            data = cart.get_cart()
        finally:
            cart.close()

        if not data.get("success"):
            error = str(data.get("error", "Cart fetch failed"))
            lowered = error.lower()
            if "timeout" in lowered or "timed out" in lowered or "max retries exceeded" in lowered or "failed to fetch cart" in lowered:
                _mark_vkusvill_backoff()
                logger.warning(f"Cart items fallback for {user_id}: {error}")
                return _fallback_cart_items(error)
            raise HTTPException(status_code=502, detail=error)

        # VkusVill sometimes returns {} for empty basket, or a dict of items instead of list
        raw_items = data.get('items', [])
        if isinstance(raw_items, dict):
            items_list = list(raw_items.items())
        elif isinstance(raw_items, list):
            items_list = [(item.get('PRODUCT_ID') if isinstance(item, dict) else None, item) for item in raw_items]
        else:
            items_list = []
            
        return {
            "items_count": data.get("items_count", 0),
            "total_price": data.get("total_price", 0),
            "items": [
                {
                    "id": item.get("PRODUCT_ID") if isinstance(item, dict) else None,
                    "basket_key": basket_key,
                    "name": item.get("NAME") if isinstance(item, dict) else "",
                    "price": float(item.get("PRICE", 0)) if isinstance(item, dict) else 0,
                    "old_price": float(item.get("BASE_PRICE", 0)) if isinstance(item, dict) else 0,
                    "quantity": _coerce_cart_numeric(item.get("Q", 0)) if isinstance(item, dict) else 0,
                    "image": (item.get("IMG") or item.get("PICTURE") or item.get("PREVIEW_PICTURE") or "") if isinstance(item, dict) else "",
                    "can_buy": str(item.get("CAN_BUY", "")).upper() in ['Y', 'TRUE', '1'] if isinstance(item, dict) else False,
                    "max_q": _coerce_cart_numeric(item.get("MAX_Q", 0)) if isinstance(item, dict) and item.get("MAX_Q") else 0,
                    "unit": item.get("MEASURE_NAME") if isinstance(item, dict) and item.get("MEASURE_NAME") else (item.get("UNIT") if isinstance(item, dict) else "шт"),
                    "step": _coerce_cart_numeric(item.get("STEP", 1)) if isinstance(item, dict) else 1,
                    "koef": _coerce_cart_numeric(item.get("KOEF", 1)) if isinstance(item, dict) else 1,
                }
                for basket_key, item in items_list if isinstance(item, dict)
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cart items error: {e}")
        raise HTTPException(status_code=500, detail="Ошибка загрузки корзины")


class CartRemoveRequest(BaseModel):
    user_id: str
    product_id: int


class CartSetQuantityRequest(BaseModel):
    user_id: str
    product_id: int
    quantity: float


def _coerce_cart_numeric(value, default=0):
    try:
        num = float(str(value).replace(',', '.'))
    except (TypeError, ValueError):
        return default
    if num.is_integer():
        return int(num)
    return num


@app.post("/api/cart/remove")
def cart_remove_endpoint(req: CartRemoveRequest, request: Request):
    """Remove a product from the user's VkusVill cart."""
    _validate_user_header(request, str(req.user_id))
    phone = _get_phone_for_user(str(req.user_id))
    if phone:
        cookies_path = _phone_cookies_path(phone)
    else:
        cookies_path = get_user_cookies_path(int(req.user_id) if req.user_id.isdigit() else req.user_id)
    if not os.path.exists(cookies_path):
        raise HTTPException(status_code=401, detail="Не авторизованы")

    try:
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        try:
            result = cart.remove(product_id=req.product_id)
        finally:
            cart.close()
        return result
    except Exception as e:
        logger.error(f"Cart remove error: {e}")
        raise HTTPException(status_code=500, detail="Ошибка удаления из корзины")


@app.post("/api/cart/set-quantity")
def cart_set_quantity_endpoint(req: CartSetQuantityRequest, request: Request):
    """Set the quantity for an existing cart line."""
    _validate_user_header(request, str(req.user_id))
    cookies_path = _resolve_cart_cookies_path(req.user_id)
    if not os.path.exists(cookies_path):
        raise HTTPException(status_code=401, detail="Не авторизованы")

    try:
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        try:
            result = cart.set_quantity(product_id=req.product_id, quantity=req.quantity)
        finally:
            cart.close()
        if result.get("success"):
            return result
        raise HTTPException(status_code=400, detail=result.get("error", "Не удалось обновить количество"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cart set quantity error: {e}")
        raise HTTPException(status_code=500, detail="Ошибка изменения количества")


class CartClearRequest(BaseModel):
    user_id: str


@app.post("/api/cart/clear")
def cart_clear_endpoint(req: CartClearRequest, request: Request):
    """Clear all items from the user's VkusVill cart."""
    _validate_user_header(request, str(req.user_id))
    user_id = req.user_id
    phone = _get_phone_for_user(user_id)
    if phone:
        cookies_path = _phone_cookies_path(phone)
    else:
        cookies_path = get_user_cookies_path(int(user_id) if user_id.isdigit() else user_id)
    if not os.path.exists(cookies_path):
        raise HTTPException(status_code=401, detail="Не авторизованы")

    try:
        cart = VkusVillCart(cookies_path=cookies_path, proxy_manager=_proxy_manager)
        try:
            result = cart.clear_all()
        finally:
            cart.close()
        return result
    except Exception as e:
        logger.error(f"Cart clear error: {e}")
        raise HTTPException(status_code=500, detail="Ошибка очистки корзины")


# ─── Scraped Image Map (lazy cache for Phase 26 image enrichment) ────────────

_scraped_image_cache = {"map": {}, "ts": 0}

def _get_scraped_image_map():
    """Load product images from scraped JSON files, cached for 5 minutes."""
    import time
    now = time.time()
    if now - _scraped_image_cache["ts"] < 300 and _scraped_image_cache["map"]:
        return _scraped_image_cache["map"]
    
    img_map = {}
    files = ["green_products.json", "red_products.json", "yellow_products.json", "products.json"]
    for fname in files:
        fpath = os.path.join(DATA_DIR, fname)
        if not os.path.exists(fpath):
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data if isinstance(data, list) else data.get("products", [])
            if isinstance(items, dict):
                items = list(items.values())
            for p in items:
                pid = str(p.get("id", ""))
                img = p.get("image", "") or p.get("image_url", "")
                if pid and img and img.startswith("http"):
                    img_map[pid] = img
        except Exception:
            pass
    
    _scraped_image_cache["map"] = img_map
    _scraped_image_cache["ts"] = now
    return img_map

# ─── History Endpoints (Phase 15: HIST-07, HIST-08) ──────────────────────────

# Common Cyrillic character confusables for fuzzy search
_CYRILLIC_CONFUSABLES = {
    'а': ['о', 'е'],
    'о': ['а'],
    'е': ['а', 'и', 'ё'],
    'и': ['е', 'ы'],
    'ы': ['и'],
    'ё': ['е'],
}

def _normalize_history_search(search: Optional[str]) -> str:
    """Normalize copied VkusVill search text into the DB-comparable form."""
    if not search:
        return ""
    normalized = search.replace('\xa0', ' ').replace('\u00a0', ' ')
    normalized = normalized.replace('\u201c', '"').replace('\u201d', '"')
    normalized = normalized.replace('\u00ab', '"').replace('\u00bb', '"')
    return normalized.strip()


def _sqlite_casefold(value):
    if value is None:
        return ""
    return str(value).casefold()


def _sanitize_subgroup_label(value: Optional[str]) -> str:
    if not value:
        return ""
    label = str(value).replace('\xa0', ' ').replace('\u00a0', ' ').strip()
    folded = label.casefold()
    if '%' in label:
        return ""
    if 'скидк' in folded:
        return ""
    return label


def _tokenize_history_search(search_norm: str) -> list[str]:
    tokens = []
    for token in search_norm.casefold().split():
        cleaned = token.strip('"\'.,:;!?()[]{}')
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _history_token_stem(token: str) -> str:
    token = token.casefold()
    if len(token) <= 4:
        return token
    # Pragmatic Russian inflection fallback:
    # keep a stable prefix so "креветки" can match "креветками",
    # "цезаря" can match "цезарь", etc.
    if len(token) >= 9:
        return token[:-3]
    if len(token) >= 6:
        return token[:-2]
    return token[:-1]


def _history_like_pattern(value):
    return "%" + value.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _build_history_search_condition(search_norm: str):
    field_expr = "py_casefold(REPLACE(pc.name, char(160), ' '))"
    params = [_history_like_pattern(search_norm.casefold())]
    clauses = [f"{field_expr} LIKE ? ESCAPE '!'"]

    tokens = _tokenize_history_search(search_norm)
    if len(tokens) > 1:
        token_clauses = []
        for token in tokens:
            token_clauses.append(f"{field_expr} LIKE ? ESCAPE '!'")
            params.append(_history_like_pattern(token))
        clauses.append(f"({' AND '.join(token_clauses)})")

        stemmed = [_history_token_stem(token) for token in tokens]
        if stemmed != tokens and all(len(token) >= 4 for token in stemmed):
            stem_clauses = []
            for token in stemmed:
                stem_clauses.append(f"{field_expr} LIKE ? ESCAPE '!'")
                params.append(_history_like_pattern(token))
            clauses.append(f"({' AND '.join(stem_clauses)})")

    return f"({' OR '.join(clauses)})", params


def _apply_history_filters(conditions, params, category, group, subgroup, filter_val):
    if category:
        conditions.append("pc.category = ?")
        params.append(category)

    if group:
        conditions.append("pc.group_name = ?")
        params.append(group)

    if subgroup:
        conditions.append("history_subgroup(pc.subgroup) = ?")
        params.append(_sanitize_subgroup_label(subgroup))

    if filter_val and filter_val != 'all':
        filter_types = [f.strip() for f in filter_val.split(',') if f.strip() in ('green', 'red', 'yellow')]
        if filter_types:
            placeholders = ','.join('?' * len(filter_types))
            conditions.append(f"pc.last_sale_type IN ({placeholders})")
            params.extend(filter_types)
        elif filter_val == 'predicted_soon':
            conditions.append("pc.total_sale_count > 0 AND pc.usual_sale_time IS NOT NULL")


def _fuzzy_search_fallback(search_norm: str, category, group, subgroup, filter_val, cursor):
    """Generate Cyrillic typo variants and rebuild WHERE clause.
    
    Only called when exact search returns 0 results.
    For a 6-char word, generates ~20-30 variants — fast on 16K rows.
    """
    search_lower = search_norm.casefold()
    variants = set()
    
    # Generate single-character substitution variants
    for i, ch in enumerate(search_lower):
        if ch in _CYRILLIC_CONFUSABLES:
            for replacement in _CYRILLIC_CONFUSABLES[ch]:
                variant = search_lower[:i] + replacement + search_lower[i+1:]
                variants.add(variant)
    
    # Also try ё→е normalization (very common: "зелёный" vs "зеленый")
    if 'ё' in search_lower:
        variants.add(search_lower.replace('ё', 'е'))
    if 'е' in search_lower:
        variants.add(search_lower.replace('е', 'ё'))
    
    if not variants:
        # No possible variants — return original empty result
        search_condition, params = _build_history_search_condition(search_norm)
        conditions = [search_condition]
        _apply_history_filters(conditions, params, category, group, subgroup, filter_val)
        where = f"WHERE {' AND '.join(conditions)}"
        return 0, where, params
    
    # Build OR query for all variants
    like_clauses = []
    params = []
    for variant in variants:
        like_clauses.append("py_casefold(REPLACE(pc.name, char(160), ' ')) LIKE ? ESCAPE '!'")
        params.append(_history_like_pattern(variant))
    
    search_condition = f"({' OR '.join(like_clauses)})"
    conditions = [search_condition]
    _apply_history_filters(conditions, params, category, group, subgroup, filter_val)
    
    where = f"WHERE {' AND '.join(conditions)}"
    
    cursor.execute(f"SELECT COUNT(*) FROM product_catalog pc {where}", params)
    total = cursor.fetchone()[0]
    
    return total, where, params

@app.get("/api/history/products")
def history_get_products(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    group: Optional[str] = Query(None),
    subgroup: Optional[str] = Query(None),
    filter: Optional[str] = Query(None),  # "all", "green", "red", "yellow", "green,red", "predicted_soon"
    sort: Optional[str] = Query("last_seen"),  # "last_seen", "most_frequent", "alphabetical"
    x_telegram_user_id: Optional[str] = Header(None, alias="X-Telegram-User-Id"),
):
    """Paginated list of all products with sale history and predictions."""
    import sqlite3 as _sqlite3
    conn = conn2 = conn3 = None
    try:
        conn = _sqlite3.connect(db.db_path, timeout=10)
        conn.row_factory = _sqlite3.Row
        conn.create_function("py_casefold", 1, _sqlite_casefold)
        conn.create_function("history_subgroup", 1, _sanitize_subgroup_label)
        c = conn.cursor()

        # Build query
        conditions = []
        params = []

        search_norm = _normalize_history_search(search)
        search_active = bool(search_norm)

        if search_active:
            # Search mode intentionally queries the full local catalog.
            # Explicit user filters still apply below; only the implicit history-only gate is removed.
            search_condition, search_params = _build_history_search_condition(search_norm)
            conditions.append(search_condition)
            params.extend(search_params)
        else:
            # When not searching, only show products that have been on sale at least once
            # (hides 16K+ seeded-only products that clutter the list with no data)
            conditions.append("pc.total_sale_count > 0")

        _apply_history_filters(conditions, params, category, group, subgroup, filter)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        # Sort
        order_map = {
            "last_seen": "pc.last_sale_at DESC NULLS LAST",
            "most_frequent": "pc.total_sale_count DESC",
            "alphabetical": "pc.name ASC",
            "predicted_soonest": "pc.last_sale_at DESC NULLS LAST",
        }
        order = order_map.get(sort, "pc.last_sale_at DESC NULLS LAST") + ", pc.product_id ASC"

        # Match total/page in a single short read snapshot.
        conn.execute("BEGIN")
        c.execute(f"SELECT COUNT(*) FROM product_catalog pc {where}", params)
        total = c.fetchone()[0]

        # Fuzzy search fallback: when exact match returns 0, try common Cyrillic typo variants
        if total == 0 and search_active:
            total, where, params = _fuzzy_search_fallback(
                search_norm, category, group, subgroup, filter, c
            )

        # Get page
        offset = (page - 1) * per_page
        c.execute(f"""
            SELECT pc.product_id, pc.name, pc.category, pc.group_name, pc.subgroup, pc.image_url,
                   pc.last_known_price, pc.total_sale_count, pc.last_sale_at,
                   pc.last_sale_type, pc.avg_discount_pct, pc.max_discount_pct,
                   pc.usual_sale_time, pc.avg_catch_window_min
            FROM product_catalog pc
            {where}
            ORDER BY {order}
            LIMIT ? OFFSET ?
        """, params + [per_page, offset])

        # v1.22 UX-BUG-01: load today's live sale types BEFORE row construction
        # so every row can carry the current-color signal for live-badge rendering.
        sale_types = _load_current_sale_types()

        products = []
        for row in c.fetchall():
            pid = row["product_id"]
            current_type = sale_types.get(str(pid))
            products.append({
                "id": pid,
                "name": row["name"],
                "category": row["category"],
                "group": row["group_name"] or "",
                "subgroup": _sanitize_subgroup_label(row["subgroup"]),
                "image_url": row["image_url"],
                "last_known_price": row["last_known_price"],
                "total_sale_count": row["total_sale_count"] or 0,
                "last_sale_at": row["last_sale_at"],
                "last_sale_type": row["last_sale_type"],
                "avg_discount_pct": row["avg_discount_pct"] or 0,
                "max_discount_pct": row["max_discount_pct"] or 0,
                "usual_time": row["usual_sale_time"],
                "avg_window_min": row["avg_catch_window_min"] or 0,
                "is_currently_on_sale": False,  # Will be enriched below
                "currentSaleType": current_type,  # v1.22 UX-BUG-01
            })

        # Check which products are currently on sale + get old_price
        if products:
            pids = [p["id"] for p in products]
            placeholders = ",".join("?" * len(pids))
            c.execute(f"""
                SELECT DISTINCT product_id FROM sale_sessions
                WHERE product_id IN ({placeholders}) AND is_active = 1
            """, pids)
            active_ids = {row["product_id"] for row in c.fetchall()}

            # Get last old_price from most recent session per product
            c.execute(f"""
                SELECT product_id, old_price FROM sale_sessions
                WHERE product_id IN ({placeholders})
                AND id IN (
                    SELECT MAX(id) FROM sale_sessions
                    WHERE product_id IN ({placeholders})
                    GROUP BY product_id
                )
            """, pids + pids)
            old_prices = {row["product_id"]: row["old_price"] for row in c.fetchall()}

            for p in products:
                # v1.22 UX-BUG-01: live AND / OR today's-proposals carries it
                p["is_currently_on_sale"] = (
                    p["id"] in active_ids or p.get("currentSaleType") is not None
                )
                p["last_old_price"] = old_prices.get(p["id"]) or 0

        conn.close()

        # Enrich products with prediction data (day_pattern, confidence)
        # Only for products that have sale history (avoid wasting time on 16K no-sale products)
        if products:
            sale_pids = [p["id"] for p in products if p.get("total_sale_count", 0) > 0]
            if sale_pids:
                try:
                    from backend.prediction import get_batch_predictions
                    predictions = get_batch_predictions(sale_pids)
                    for p in products:
                        pred = predictions.get(p["id"])
                        if pred:
                            p["day_pattern"] = pred.get("day_pattern")
                            p["confidence"] = pred.get("confidence")
                            p["confidence_pct"] = pred.get("confidence_pct", 0)
                except Exception as pred_err:
                    logger.warning(f"History batch predictions error: {pred_err}")

        # Enrich products missing images from scraped JSON files (Phase 26)
        missing_img = [p for p in products if not p.get("image_url")]
        if missing_img:
            img_map = _get_scraped_image_map()
            update_pairs = []  # (image_url, product_id) for DB update
            for p in missing_img:
                img = img_map.get(p["id"])
                if img:
                    p["image_url"] = img
                    update_pairs.append((img, p["id"]))
            # Persist images to DB so they're available next time
            if update_pairs:
                try:
                    conn3 = _sqlite3.connect(db.db_path, timeout=5)
                    c3 = conn3.cursor()
                    c3.executemany(
                        "UPDATE product_catalog SET image_url = ? WHERE product_id = ? AND (image_url IS NULL OR image_url = '')",
                        update_pairs
                    )
                    conn3.commit()
                    conn3.close()
                except Exception:
                    pass  # Non-critical, will retry next request

        # Get categories for filter
        conn2 = _sqlite3.connect(db.db_path, timeout=10)
        conn2.row_factory = _sqlite3.Row
        c2 = conn2.cursor()
        c2.execute("""
            SELECT DISTINCT category, COUNT(*) as cnt
            FROM product_catalog
            WHERE category IS NOT NULL AND category != ''
            GROUP BY category
            ORDER BY cnt DESC
        """)
        categories = [{"id": r["category"], "label": r["category"], "count": r["cnt"]} for r in c2.fetchall()]
        
        # Get groups with subgroups for hierarchical filtering (v1.7)
        c2.execute("""
            SELECT group_name, subgroup, COUNT(*) as cnt
            FROM product_catalog
            WHERE group_name IS NOT NULL AND group_name != ''
            GROUP BY group_name, subgroup
            ORDER BY COUNT(*) DESC
        """)
        groups_raw = c2.fetchall()
        groups_dict = {}
        for r in groups_raw:
            gname = r["group_name"]
            sg = _sanitize_subgroup_label(r["subgroup"])
            cnt = r["cnt"]
            if gname not in groups_dict:
                groups_dict[gname] = {"name": gname, "count": 0, "subgroups": []}
            groups_dict[gname]["count"] += cnt
            if sg:
                existing = next((x for x in groups_dict[gname]["subgroups"] if x["name"] == sg), None)
                if existing is None:
                    groups_dict[gname]["subgroups"].append({"name": sg, "count": cnt})
                else:
                    existing["count"] += cnt
        groups = sorted(groups_dict.values(), key=lambda x: x["count"], reverse=True)
        conn2.close()

        pages = (total + per_page - 1) // per_page

        return {
            "products": products,
            "total": total,
            "page": page,
            "pages": pages,
            "per_page": per_page,
            "categories": categories,
            "groups": groups,
        }
    except Exception as e:
        logger.error("History products error: %s", type(e).__name__)
        raise HTTPException(status_code=503 if isinstance(e, _sqlite3.OperationalError) else 500, detail="History unavailable") from None
    finally:
        for connection in (conn, conn2, conn3):
            if connection is not None:
                connection.close()


@app.get("/api/groups")
def get_groups(request: Request):
    """
    Return all available groups with their subgroup lists.
    Used by frontend to populate filter chips.
    Supports:
    - ?scope=active: only groups with currently-on-sale products
    - ?scope=history: only groups with any recorded sale history
    - ?scope=all: full catalog
    """
    import sqlite3 as _sqlite3
    conn = None
    try:
        scope = request.query_params.get("scope", "all")
        conn = _sqlite3.connect(db.db_path, timeout=10)
        conn.row_factory = _sqlite3.Row
        c = conn.cursor()

        if scope == "active":
            # Only groups/subgroups that have products currently on sale
            c.execute("""
                SELECT pc.group_name, pc.subgroup, COUNT(*) as cnt
                FROM product_catalog pc
                INNER JOIN sale_sessions ss ON ss.product_id = pc.product_id AND ss.is_active = 1
                WHERE pc.group_name IS NOT NULL AND pc.group_name != ''
                GROUP BY pc.group_name, pc.subgroup
                ORDER BY COUNT(*) DESC
            """)
        elif scope == "history":
            # Only groups/subgroups that have at least one historical sale.
            # This matches the default history page dataset (pc.total_sale_count > 0).
            c.execute("""
                SELECT group_name, subgroup, COUNT(*) as cnt
                FROM product_catalog
                WHERE group_name IS NOT NULL
                  AND group_name != ''
                  AND total_sale_count > 0
                GROUP BY group_name, subgroup
                ORDER BY COUNT(*) DESC
            """)
        else:
            # All groups from the local catalog. Search mode relies on this broader scope.
            c.execute("""
                SELECT group_name, subgroup, COUNT(*) as cnt
                FROM product_catalog
                WHERE group_name IS NOT NULL AND group_name != ''
                GROUP BY group_name, subgroup
                ORDER BY COUNT(*) DESC
            """)

        rows = c.fetchall()
        conn.close()

        groups_dict = {}
        for r in rows:
            gname = r["group_name"]
            sg = _sanitize_subgroup_label(r["subgroup"])
            cnt = r["cnt"]
            if gname not in groups_dict:
                groups_dict[gname] = {"name": gname, "count": 0, "subgroups": []}
            groups_dict[gname]["count"] += cnt
            if sg:
                existing = next((x for x in groups_dict[gname]["subgroups"] if x["name"] == sg), None)
                if existing is None:
                    groups_dict[gname]["subgroups"].append({"name": sg, "count": cnt})
                else:
                    existing["count"] += cnt

        groups = sorted(groups_dict.values(), key=lambda x: x["count"], reverse=True)
        return {"groups": groups}
    except Exception as e:
        logger.error("Groups endpoint error: %s", type(e).__name__)
        raise HTTPException(status_code=503 if isinstance(e, _sqlite3.OperationalError) else 500, detail="Groups unavailable") from None
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/history/product/{product_id}")
def history_get_product_detail(product_id: str):
    """Full detail for one product: info + prediction + session history."""
    try:
        from backend.prediction import get_product_history_detail
        detail = get_product_history_detail(product_id)
        if not detail.get("product"):
            raise HTTPException(status_code=404, detail="Product not found")
        return detail
    except HTTPException:
        raise
    except Exception as e:
        logger.error("History detail error: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="History detail unavailable") from None


# ─── Bug Reports (v1.16) ──────────────────────────────────────────────────────

BUG_REPORTS_DIR = os.path.join(DATA_DIR, "bug_reports")
BUG_REPORT_MAX_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MB
BUG_REPORT_TEXT_MIN = 10
BUG_REPORT_TEXT_MAX = 2000
BUG_REPORT_CATEGORIES = {"cart", "login", "scrape", "ui", "other"}
BUG_REPORTS_LAST_READ_PATH = os.path.join(DATA_DIR, "bug_reports_last_read.json")


def _ensure_bug_reports_dir():
    os.makedirs(BUG_REPORTS_DIR, exist_ok=True)


def _bug_report_filename(timestamp_iso: str) -> tuple[str, str]:
    """Generate filename prefix `<safe-timestamp>_<random8>` and full report path."""
    safe_ts = timestamp_iso.replace(":", "-").replace(".", "-")
    suffix = secrets.token_hex(4)  # 8 hex chars
    prefix = f"{safe_ts}_{suffix}"
    return prefix, os.path.join(BUG_REPORTS_DIR, f"{prefix}.json")


def _list_bug_reports() -> List[dict]:
    """Return list of bug-report metadata (newest first), each with filename + summary fields."""
    _ensure_bug_reports_dir()
    entries = []
    for fname in os.listdir(BUG_REPORTS_DIR):
        if not fname.endswith(".json"):
            continue
        fpath = os.path.join(BUG_REPORTS_DIR, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                payload = json.load(f)
            prefix = fname[:-5]  # strip .json
            photo_path = os.path.join(BUG_REPORTS_DIR, f"{prefix}.jpg")
            entries.append({
                "filename": fname,
                "timestamp": payload.get("timestamp", ""),
                "telegram_id": payload.get("telegram_id", ""),
                "category": payload.get("category", "other"),
                "text_preview": (payload.get("text", "") or "")[:200],
                "has_photo": os.path.exists(photo_path),
                "mtime": os.path.getmtime(fpath),
            })
        except Exception as e:
            logger.warning(f"Bug report {fname} unreadable: {e}")
    entries.sort(key=lambda r: r["mtime"], reverse=True)
    return entries


def _bug_reports_unread_count() -> int:
    """Count of bug reports newer than the admin's last-read timestamp."""
    if not os.path.exists(BUG_REPORTS_LAST_READ_PATH):
        return len([f for f in os.listdir(BUG_REPORTS_DIR) if f.endswith(".json")]) if os.path.isdir(BUG_REPORTS_DIR) else 0
    try:
        with open(BUG_REPORTS_LAST_READ_PATH, "r", encoding="utf-8") as f:
            last_read_at = float(json.load(f).get("last_read_at", 0))
    except Exception:
        return 0
    if not os.path.isdir(BUG_REPORTS_DIR):
        return 0
    return sum(
        1
        for fname in os.listdir(BUG_REPORTS_DIR)
        if fname.endswith(".json")
        and os.path.getmtime(os.path.join(BUG_REPORTS_DIR, fname)) > last_read_at
    )


@app.post("/api/bug-reports")
async def submit_bug_report(
    request: Request,
    text: str = Form(...),
    category: str = Form(...),
    telegram_id: str = Form(...),
    route: Optional[str] = Form(None),
    viewport: Optional[str] = Form(None),
    user_agent: Optional[str] = Form(None),
    app_version: Optional[str] = Form(None),
    console_logs: Optional[str] = Form(None),
    photo: Optional[UploadFile] = File(None),
):
    """Accept a bug report from an authenticated MiniApp user.

    Stores `<timestamp>_<id>.json` in data/bug_reports/. If a photo is attached,
    it's saved alongside as `<same-prefix>.jpg`. Returns the report_id on success.
    """
    # Auth: must match the X-Telegram-User-Id header / initData (BUG-06)
    _validate_user_header(request, str(telegram_id))

    # Validate text length (BUG-02)
    text = (text or "").strip()
    if not (BUG_REPORT_TEXT_MIN <= len(text) <= BUG_REPORT_TEXT_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"Text must be {BUG_REPORT_TEXT_MIN}-{BUG_REPORT_TEXT_MAX} chars",
        )

    # Validate category
    if category not in BUG_REPORT_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Category must be one of {sorted(BUG_REPORT_CATEGORIES)}",
        )

    # Parse console logs JSON if provided (BUG-04)
    console_buffer: List[Any] = []
    if console_logs:
        try:
            parsed = json.loads(console_logs)
            if isinstance(parsed, list):
                console_buffer = parsed[-100:]  # cap at 100 entries
        except (json.JSONDecodeError, ValueError):
            logger.warning(f"Bug report from {telegram_id}: console_logs not valid JSON, ignoring")

    # Validate and read photo first (so we don't write a JSON for a corrupt photo) (BUG-07)
    photo_bytes: Optional[bytes] = None
    if photo is not None and photo.filename:
        if not (photo.content_type or "").startswith("image/"):
            raise HTTPException(status_code=400, detail="Photo must be an image/* mime type")
        photo_bytes = await photo.read()
        if len(photo_bytes) > BUG_REPORT_MAX_PHOTO_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"Photo exceeds {BUG_REPORT_MAX_PHOTO_BYTES // (1024 * 1024)}MB limit",
            )
        # Validate it's actually decodable as an image (corrupt-byte rejection)
        try:
            from PIL import Image
            from io import BytesIO
            img = Image.open(BytesIO(photo_bytes))
            img.verify()  # raises on corrupt data
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Photo could not be decoded: {e}")

    # All validation passed — write files
    _ensure_bug_reports_dir()
    from datetime import timezone as _tz
    timestamp_iso = datetime.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    prefix, report_path = _bug_report_filename(timestamp_iso)

    payload = {
        "report_id": prefix,
        "telegram_id": str(telegram_id),
        "timestamp": timestamp_iso,
        "category": category,
        "text": text,
        "route": route or "",
        "viewport": viewport or "",
        "user_agent": user_agent or "",
        "app_version": app_version or "",
        "console_logs": console_buffer,
        "has_photo": photo_bytes is not None,
    }

    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        if photo_bytes is not None:
            photo_path = os.path.join(BUG_REPORTS_DIR, f"{prefix}.jpg")
            with open(photo_path, "wb") as f:
                f.write(photo_bytes)
    except Exception as e:
        logger.error(f"Bug report write failed for {telegram_id}: {e}")
        # Cleanup partial state
        try:
            os.remove(report_path)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Failed to save bug report")

    logger.info(
        f"Bug report saved: {prefix} | telegram_id={telegram_id} category={category} "
        f"text_len={len(text)} photo={photo_bytes is not None} logs={len(console_buffer)}"
    )
    return {"success": True, "report_id": prefix}


@app.get("/api/admin/bug-reports")
def admin_list_bug_reports(
    limit: int = Query(50, ge=1, le=500),
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """List recent bug reports for the admin (text preview only, no full payload)."""
    _require_token(token)
    reports = _list_bug_reports()[:limit]

    # Mark as read for unread-count badge
    try:
        _ensure_bug_reports_dir()
        with open(BUG_REPORTS_LAST_READ_PATH, "w", encoding="utf-8") as f:
            json.dump({"last_read_at": _time.time()}, f)
    except Exception as e:
        logger.warning(f"Failed to update bug-reports last-read marker: {e}")

    return {
        "total": len(reports),
        "reports": [
            {k: v for k, v in r.items() if k != "mtime"}
            for r in reports
        ],
    }


@app.get("/api/admin/bug-reports/{report_id}")
def admin_get_bug_report(
    report_id: str,
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Read a single bug-report's full payload (excluding the photo binary)."""
    _require_token(token)
    # Sanitize report_id to prevent path traversal
    if "/" in report_id or "\\" in report_id or ".." in report_id:
        raise HTTPException(status_code=400, detail="Invalid report_id")
    report_path = os.path.join(BUG_REPORTS_DIR, f"{report_id}.json")
    if not os.path.exists(report_path):
        raise HTTPException(status_code=404, detail="Report not found")
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        photo_path = os.path.join(BUG_REPORTS_DIR, f"{report_id}.jpg")
        payload["has_photo"] = os.path.exists(photo_path)
        return payload
    except Exception as e:
        logger.error(f"Bug report {report_id} read failed: {e}")
        raise HTTPException(status_code=500, detail="Could not read report")


@app.get("/api/admin/bug-reports/{report_id}/photo")
def admin_get_bug_report_photo(
    report_id: str,
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Serve the photo for a bug report, if any."""
    _require_token(token)
    if "/" in report_id or "\\" in report_id or ".." in report_id:
        raise HTTPException(status_code=400, detail="Invalid report_id")
    photo_path = os.path.join(BUG_REPORTS_DIR, f"{report_id}.jpg")
    if not os.path.exists(photo_path):
        raise HTTPException(status_code=404, detail="No photo for this report")
    return FileResponse(photo_path, media_type="image/jpeg")


# ─── Admin Endpoints ──────────────────────────────────────────────────────────

@app.get("/admin/status")
def admin_get_status(token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """Return current scraper status and product counts."""
    _require_token(token)
    counts = {"green": 0, "red": 0, "yellow": 0, "total": 0, "updatedAt": None, "greenLiveCount": 0}
    # v1.26 Phase 84.7 / 2026-08-13: use per-color defaults
    # (green=45, red=30, yellow=30) from DEFAULT_STALE_THRESHOLDS_MINUTES.
    source_freshness, _, _ = _build_source_freshness()
    cycle_state = _load_cycle_state()
    if os.path.exists(PROPOSALS_PATH):
        try:
            with open(PROPOSALS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            products = data.get("products", [])
            counts["total"] = len(products)
            counts["green"] = sum(1 for p in products if p.get("type") == "green")
            counts["red"] = sum(1 for p in products if p.get("type") == "red")
            counts["yellow"] = sum(1 for p in products if p.get("type") == "yellow")
            counts["updatedAt"] = data.get("updatedAt")
            counts["greenLiveCount"] = data.get("greenLiveCount", 0)
        except Exception:
            pass
    # v1.30 GREEN-UP-01/04: mirror the green visibility decision and flag the
    # two states that killed us: a snapshot nobody refreshed, and zero green
    # cards while VkusVill reported live green offers.
    _green_path = os.path.join(DATA_DIR, "green_products.json")
    _green_snapshot_empty = True
    _green_empty_reason = None
    _green_age_minutes = None
    if os.path.exists(_green_path):
        try:
            _green_age_minutes = round((_time.time() - os.path.getmtime(_green_path)) / 60, 1)
            with open(_green_path, "r", encoding="utf-8") as _gf:
                _gd = json.load(_gf)
            _gp = _gd.get("products", _gd) if isinstance(_gd, dict) else _gd
            _green_snapshot_empty = len(_gp) == 0
            if isinstance(_gd, dict):
                _green_empty_reason = _gd.get("empty_reason")
        except Exception:
            pass
    _g_visible, _g_reason = green_visibility(
        is_stale=False,
        has_snapshot_products=not _green_snapshot_empty,
        empty_reason=_green_empty_reason,
    )
    counts["greenSuppressed"] = None if _g_visible else _g_reason
    counts["greenAgeMinutes"] = _green_age_minutes
    _green_alerts: list[str] = []
    _green_interval_min = DEFAULT_STALE_THRESHOLDS_MINUTES["green"]
    if _green_age_minutes is not None and _green_age_minutes > 2 * _green_interval_min:
        _green_alerts.append(f"green_snapshot_stale:{_green_age_minutes}m")
    if counts["green"] == 0 and (counts.get("greenLiveCount") or 0) > 0:
        _green_alerts.append("green_zero_with_live_count")
    counts["greenAlerts"] = _green_alerts or None

    # Technical cookie health
    tech_cookies_path = os.path.join(DATA_DIR, "cookies.json")
    cookie_health = {"exists": False, "age_days": None, "expired": False}
    if os.path.exists(tech_cookies_path):
        cookie_health["exists"] = True
        age_days = (_time.time() - os.path.getmtime(tech_cookies_path)) / 86400
        cookie_health["age_days"] = round(age_days, 1)
        cookie_health["expired"] = age_days > 60
    cookie_health["green_missing"] = not os.path.exists(os.path.join(DATA_DIR, "green_products.json"))

    # Bug reports counts (v1.16 BUG-09)
    bug_reports_count = 0
    if os.path.isdir(BUG_REPORTS_DIR):
        bug_reports_count = sum(
            1 for fname in os.listdir(BUG_REPORTS_DIR) if fname.endswith(".json")
        )
    bug_reports_unread = _bug_reports_unread_count()

    # v1.30 (2026-11-18): `scraper_status` is populated by the scraper runner inside
    # THIS process, but scraping actually runs in the separate scheduler service, so
    # over the admin API it always came back as "never ran" (every field None) while
    # cycles were in fact healthy every few minutes. Fill the blanks from cycleState,
    # which the scheduler writes after every cycle — an empty block is misleading.
    _cs = cycle_state or {}
    _cs_sources = dict(_cs.get("sources") or {})
    for _extra in ("merge", "notifier"):
        if isinstance(_cs.get(_extra), dict):
            _cs_sources[_extra] = _cs[_extra]
    for _name, _info in _cs_sources.items():
        if not isinstance(_info, dict):
            continue
        _row = scraper_status.setdefault(
            _name, {"running": False, "last_run": None, "exit_code": None, "last_output": ""}
        )
        if _row.get("last_run") is None:
            _row["last_run"] = _info.get("updated_at") or _cs.get("cycle_finished_at")
        if not _row.get("last_output"):
            _row["last_output"] = _info.get("status_text") or ""

    return {
        "scrapers": scraper_status,
        "data": counts,
        "techCookies": cookie_health,
        "sourceFreshness": source_freshness,
        "cycleState": cycle_state,
        "cartDiagnostics": _build_cart_diagnostics(),
        "bugReports": {
            "count": bug_reports_count,
            "unread": bug_reports_unread,
        },
        # v1.19 Phase 61 OBS-03: unified reliability view for the admin
        # dashboard. Same shape as /api/health/deep but without rate limiting
        # since this route is already authenticated.
        "reliability": _build_reliability_snapshot(),
    }


@app.post("/api/admin/tech-login")
async def admin_tech_login(req: TechLoginRequest, token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """Start tech account login via nodriver (admin-only). Saves to data/cookies.json.
    Reuses the existing auth_login flow with a synthetic user_id='__tech__'.
    """
    _require_token(token)

    phone_raw = _normalize_phone(req.phone)
    if not phone_raw:
        raise HTTPException(status_code=400, detail="Некорректный формат телефона")

    # Reuse the existing auth_login endpoint logic which already handles
    # Windows event loop, nodriver patching, rate limits, etc.
    fake_req = AuthPhoneRequest(user_id="__tech__", phone=phone_raw, force_sms=True)
    result = await auth_login(fake_req)
    return {"success": result.get("success", False), "message": result.get("message", "")}


@app.post("/api/admin/tech-verify")
async def admin_tech_verify(req: TechCodeRequest, token: Optional[str] = Header(None, alias="X-Admin-Token")):
    """Submit SMS code for tech account, save cookies to data/cookies.json.
    Reuses auth_verify with user_id='__tech__', then copies cookies to data/cookies.json.
    """
    _require_token(token)

    # Reuse existing auth_verify which handles nodriver code submission
    fake_req = AuthCodeRequest(user_id="__tech__", code=req.code)
    result = await auth_verify(fake_req)

    if result.get("success"):
        # auth_verify saved cookies to data/auth/{phone}/cookies.json
        # Copy them to data/cookies.json for the green scraper
        phone = result.get("phone") or _login_sessions.get("__tech__", {}).get("phone", "")
        if phone:
            src = _phone_cookies_path(phone)
            dst = os.path.join(DATA_DIR, "cookies.json")
            if os.path.exists(src):
                import shutil
                shutil.copy2(src, dst)
                logger.info(f"Tech verify: copied {src} -> {dst}")
        profile_dir = result.get("profile_dir")
        if profile_dir:
            try:
                if _copy_tech_profile(profile_dir):
                    logger.info(f"Tech verify: copied profile {profile_dir} -> {TECH_PROFILE_DIR}")
            except Exception as exc:
                logger.warning(f"Tech verify: failed to copy profile from {profile_dir}: {exc}")
        return {"success": True, "message": "Техническая авторизация успешна. Куки обновлены."}

    return {"success": False, "message": result.get("message", "Не удалось подтвердить вход")}


@app.get("/api/admin/egress-probe")
def admin_egress_probe(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """v1.30 GREEN-EGRESS-01: which bridge can actually reach VkusVill?

    Runs the same route-aware preflight the scheduler uses, but from the backend
    process, so the answer is observable over HTTP instead of requiring SSH
    (port 22 is blocked by DPI on this host). Returns the per-route verdict and
    which route the probe would drive Chrome to.

    ``route`` is "urnetwork" (pinned URnetwork bridge on :10809) or "vless"
    (leastPing balancer on :10808). ``ok: false`` on both means no egress works
    and green cycles cannot run at all.
    """
    _require_token(token)
    out: dict = {"routes": [], "route": None, "ok": False}
    try:
        from vless import preflight

        for route, proxy in preflight._BRIDGE_PROXIES:
            single = preflight._probe_once(proxy, preflight._PROBE_TIMEOUT_S_FLOOR, route)
            out["routes"].append(
                {
                    "route": route,
                    "proxy": proxy,
                    "ok": single.ok,
                    "status": single.status,
                    "reason": single.reason,
                    "elapsed_s": round(single.elapsed_s, 2),
                }
            )
        for entry in out["routes"]:
            if entry["ok"]:
                out["route"] = entry["route"]
                out["ok"] = True
                break
    except Exception as exc:  # noqa: BLE001 — diagnostic endpoint
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


@app.get("/api/admin/green-uptime")
def admin_green_uptime_report(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
    hours: int = Query(168, ge=1, le=24 * 30),
    tail: int = Query(0, ge=0, le=200),
):
    """v1.30 GREEN-UP-03: the 168-hour green uptime proof, computed on demand.

    Verdicts: ``no_data`` / ``insufficient`` (<24 h of records) / ``healthy``
    (zero gap incidents and zero false zeros) / ``incident`` (at least one).
    A gap incident = more than 45 minutes without a successful green cycle;
    a false zero = a cycle that claimed success with zero products and no
    legitimate ``source_empty`` reason.
    """
    _require_token(token)
    report = _uptime_summarize(_GREEN_UPTIME_PATH, window_hours=hours)
    if tail:
        # last N raw records — see which cycles failed and how long they took
        report["recent"] = _uptime_recent(_GREEN_UPTIME_PATH, tail)
    return report


@app.post("/api/admin/run/{scraper}")
def admin_run_scraper(
    scraper: str,
    background_tasks: BackgroundTasks,
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Run a specific scraper: green | red | yellow | merge | login | all"""
    # Keep categories public even though this generic route is declared first.
    if scraper == "categories":
        return admin_run_categories(token=token)
    if scraper == "catalog-discovery":
        return admin_run_catalog_discovery(token=token)

    _require_token(token)

    script_map = {
        "green":      os.path.join(BASE_PROJECT_DIR, "scrape_green.py"),
        "red":        os.path.join(BASE_PROJECT_DIR, "scrape_red.py"),
        "yellow":     os.path.join(BASE_PROJECT_DIR, "scrape_yellow.py"),
        "merge":      os.path.join(BASE_PROJECT_DIR, "scrape_merge.py"),
        "login":      os.path.join(BASE_PROJECT_DIR, "login.py"),
    }

    if scraper == "all":
        # BACK-01 / BUG-046: Run all scrapers then merge ONCE after all complete.
        # Previously each ran independently with no merge.
        def run_all_with_merge():
            succeeded = []
            for name in ["green", "red", "yellow"]:
                _run_script(name, script_map[name])
                # Wait for completion
                while scraper_status[name]["running"]:
                    _time.sleep(0.2)
                if scraper_status[name].get("exit_code") == 0:
                    succeeded.append(name)
            # Merge if at least one scraper succeeded
            if succeeded:
                _run_script("merge", script_map["merge"])
                log_buffer.append(f"[all] Auto-merge after {len(succeeded)}/3 scrapers: {succeeded}")
            else:
                log_buffer.append("[all] Skipping merge — all scrapers failed")

        background_tasks.add_task(run_all_with_merge)
        return {"started": ["green", "red", "yellow"], "message": "All scrapers queued (auto-merge on completion)"}

    if scraper not in script_map:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown scraper '{scraper}'. Use: green, red, yellow, merge, login, all",
        )

    def worker_with_merge():
        # First run the requested script
        _run_script(scraper, script_map[scraper])
        while scraper_status[scraper]["running"]:
            _time.sleep(0.2)

        if scraper_status[scraper].get("exit_code") == 0:
            # Only merge after a successful scraper run.
            _run_script("merge", script_map["merge"])
        else:
            log_buffer.append(
                f"[{scraper}] Skipping auto-merge because scraper finished with exit {scraper_status[scraper].get('exit_code')}"
            )

    background_tasks.add_task(worker_with_merge)
    return {"started": scraper, "message": f"{scraper} scraper started in background (auto-merge on completion)"}


@app.post("/api/admin/run/categories")
def admin_run_categories(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Run category scraper + auto-merge in sequence (background).
    Populates category_db.json then rebuilds proposals.json with new categories.
    """
    # No token required — this is a user-facing feature (button on main page)
    lock = _run_locks["categories"]
    with lock:
        if scraper_status["categories"]["running"]:
            return {"started": False, "message": "Categories scraper already running"}
        scraper_status["categories"]["running"] = True
        scraper_status["categories"]["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        scraper_status["categories"]["last_output"] = ""

    categories_script = os.path.join(BASE_PROJECT_DIR, "scrape_categories.py")
    merge_script = os.path.join(BASE_PROJECT_DIR, "scrape_merge.py")

    def worker():
        lines: list = []
        try:
            # Phase 1: build category_db.json
            proc = subprocess.Popen(
                [sys.executable, categories_script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=BASE_PROJECT_DIR, text=True, encoding="utf-8", errors="replace",
            )
            for line in proc.stdout:
                line = line.rstrip()
                lines.append(line)
                log_buffer.append(f"[categories] {line}")
                scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])
            proc.wait()
            scraper_status["categories"]["exit_code"] = proc.returncode
            log_buffer.append(f"[categories] Finished (exit {proc.returncode}), auto-merging...")
            lines.append(f"[categories] Finished (exit {proc.returncode}), auto-merging...")
            scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])

            # Phase 2: re-merge so proposals.json picks up new categories
            proc2 = subprocess.Popen(
                [sys.executable, merge_script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=BASE_PROJECT_DIR, text=True, encoding="utf-8", errors="replace",
            )
            for line in proc2.stdout:
                line = line.rstrip()
                lines.append(line)
                log_buffer.append(f"[categories/merge] {line}")
                scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])
            proc2.wait()
            scraper_status["categories"]["exit_code"] = proc2.returncode if proc.returncode == 0 else proc.returncode
            log_buffer.append(f"[categories] Auto-merge done (exit {proc2.returncode})")
            lines.append(f"[categories] Auto-merge done (exit {proc2.returncode})")
            scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])
        except Exception as exc:
            log_buffer.append(f"[categories] Exception: {exc}")
            scraper_status["categories"]["exit_code"] = -1
            lines.append(f"[categories] Exception: {exc}")
            scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])
        finally:
            scraper_status["categories"]["running"] = False
            scraper_status["categories"]["last_output"] = "\n".join(lines[-40:])

    threading.Thread(target=worker, daemon=True).start()
    return {"started": "categories", "message": "Category scraper started (auto-merge on completion)"}


@app.get("/api/admin/run/categories/status")
def admin_categories_status():
    """Return current status of the categories scraper."""
    return scraper_status["categories"]


@app.post("/api/admin/run/catalog-discovery")
def admin_run_catalog_discovery(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Run catalog discovery in the background without auto-merging."""
    lock = _run_locks["catalog_discovery"]
    with lock:
        if scraper_status["catalog_discovery"]["running"]:
            return {"started": False, "message": "Catalog discovery already running"}
        scraper_status["catalog_discovery"]["running"] = True
        scraper_status["catalog_discovery"]["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        scraper_status["catalog_discovery"]["last_output"] = ""

    def worker():
        lines: list[str] = []
        try:
            proc = subprocess.Popen(
                [sys.executable, CATALOG_DISCOVERY_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=BASE_PROJECT_DIR,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONPATH": BASE_PROJECT_DIR},
            )
            _scraper_processes["catalog_discovery"] = proc
            for line in proc.stdout:
                line = line.rstrip()
                lines.append(line)
                log_buffer.append(f"[catalog_discovery] {line}")
                scraper_status["catalog_discovery"]["last_output"] = "\n".join(lines[-40:])
            proc.wait()
            scraper_status["catalog_discovery"]["exit_code"] = proc.returncode
            log_buffer.append(f"[catalog_discovery] Finished (exit {proc.returncode})")
            lines.append(f"[catalog_discovery] Finished (exit {proc.returncode})")
            scraper_status["catalog_discovery"]["last_output"] = "\n".join(lines[-40:])
        except Exception as exc:
            log_buffer.append(f"[catalog_discovery] Exception: {exc}")
            scraper_status["catalog_discovery"]["exit_code"] = -1
            lines.append(f"[catalog_discovery] Exception: {exc}")
            scraper_status["catalog_discovery"]["last_output"] = "\n".join(lines[-40:])
        finally:
            scraper_status["catalog_discovery"]["running"] = False
            scraper_status["catalog_discovery"]["last_output"] = "\n".join(lines[-40:])
            _scraper_processes.pop("catalog_discovery", None)

    threading.Thread(target=worker, daemon=True).start()
    return {"started": "catalog_discovery", "message": "Catalog discovery started"}


@app.get("/api/admin/run/catalog-discovery/status")
def admin_catalog_discovery_status():
    """Return current status of catalog discovery plus source-level state."""
    return {
        "status": scraper_status["catalog_discovery"],
        "state": _load_catalog_discovery_state(),
    }


def _read_log_tail(path: str, n: int, chunk_size: int = 64 * 1024) -> list[str]:
    """Return the last ``n`` log lines without loading the whole file.

    Reads backwards in chunks until ``n+1`` newlines are collected; cost is
    O(size of tail), not O(file). UTF-8 continuation bytes are all >= 0x80,
    so a 0x0A byte is always a real newline, and byte-level buffering is safe.
    """
    buf = b""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        pos = size
        while pos > 0 and buf.count(b"\n") <= n:
            read_now = min(chunk_size, pos)
            pos -= read_now
            f.seek(pos)
            buf = f.read(read_now) + buf
    text = buf.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if pos > 0 and lines:
        lines = lines[1:]  # first element is a partial line from a later chunk
    if lines and lines[-1] == "":
        lines.pop()  # file ends with "\n" — not a real log line
    return [l.rstrip() for l in lines[-n:]]


@app.get("/admin/logs")
def admin_get_logs(
    n: int = Query(100, ge=1, le=300),
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Return last N log lines from scheduler.log + in-memory buffer.

    v1.29: reads the tail by seeking from the end of the file instead of
    ``f.readlines()`` on the whole file. With a multi-MB scheduler.log the
    old full read took >90 s and effectively timed out the endpoint.
    """
    _require_token(token)
    lines = []
    # Primary source: scheduler.log (where the scheduler service writes)
    scheduler_log = os.path.join(BASE_PROJECT_DIR, "logs", "scheduler.log")
    if os.path.exists(scheduler_log):
        try:
            lines = _read_log_tail(scheduler_log, n)
        except Exception:
            pass
    # Supplement with in-memory buffer (from admin-triggered runs)
    buffer_lines = list(log_buffer)
    if buffer_lines:
        lines.extend(buffer_lines[-n:])
    # Return last N combined
    lines = lines[-n:]
    return {"lines": lines, "total": len(lines)}


@app.get("/admin/proxy-stats")
def admin_proxy_stats(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Return VLESS pool statistics for the admin dashboard.

    v1.15 migrated the free SOCKS5 pool to VLESS+Reality behind a local
    xray-core bridge. This endpoint was left reading the frozen
    ``working_proxies.json`` cache until v1.26 — wiring it to the live
    VLESS pool (via ``_proxy_manager.pool_snapshot()`` +
    ``data/vless_pool.json``) closes that gap. See
    ``.planning/phases/`` for the migration history.

    Output shape is backward-compatible with ``backend/admin.html``:
    ``pool_size``, ``min_healthy``, ``healthy``, ``cache_age_min``,
    ``last_refresh``, ``proxies[]`` each with
    ``{addr, speed, protocol, alive, tested_ago_min, tested_at}``.
    """
    _require_token(token)

    # v1.27 hotfix 2026-05-23: pool_size + last_refresh used to come from
    # _proxy_manager.pool_snapshot() (in-memory state of THIS backend
    # process). But the actual refreshing happens in a SEPARATE scheduler
    # process — its VlessProxyManager keeps a different in-memory state.
    # The backend singleton's snapshot was effectively frozen at startup,
    # showing pool_size=0 / last_refresh from hours ago even when the
    # on-disk pool had 2 fresh nodes. The fix: derive size+timestamp from
    # data/vless_pool.json (single source of truth, written by whichever
    # process refreshed the pool last) and only use _proxy_manager for
    # success-rate / active-outbounds counters that are genuinely
    # local-process state.
    from vless import pool_state as _pool_state
    from vless.manager import MIN_HEALTHY as _MIN_HEALTHY
    pool_data = _pool_state.load()
    nodes: list[dict] = pool_data.get("nodes", []) if isinstance(pool_data, dict) else []
    pool_size = len(nodes)
    min_healthy = _MIN_HEALTHY
    last_refresh_iso = pool_data.get("updated_at") if isinstance(pool_data, dict) else None

    # success_rate / active_outbounds remain in-process — they reflect the
    # backend's own xray bridge usage, not the scheduler's.
    snap = _proxy_manager.pool_snapshot()
    dead_count = snap.get("dead_by_success_rate_count", 0)
    active_outbounds = snap.get("active_outbounds", 0)

    # Cache age in minutes (table header "Обновлено ... мин./ч. назад").
    cache_age_min: Optional[float] = None
    if last_refresh_iso:
        try:
            lr = datetime.fromisoformat(last_refresh_iso)
            cache_age_min = round((datetime.now() - lr).total_seconds() / 60, 1)
        except Exception:
            pass

    proxies_out: list[dict] = []
    for entry in nodes:
        host = str(entry.get("host") or "")
        port = entry.get("port") or ""
        addr = f"{host}:{port}" if host and port else (host or "?")

        # Probe speed is captured at admission time in extra.probe_speed_s.
        extra = entry.get("extra") or {}
        try:
            speed = round(float(extra.get("probe_speed_s") or 0.0), 2)
        except (TypeError, ValueError):
            speed = 0.0

        # REL-15 per-node alive signal: dead iff success_rate is known-bad.
        # Unknown rates (< 20 samples) are treated as alive — matches the
        # conservative _is_node_dead() logic used by active_outbounds.
        rate = _proxy_manager.success_rate(host) if host else None
        is_dead = rate is not None and rate < 0.1

        # "Tested ago" uses the pool's verified_at timestamp — stamped when
        # the admission probe passed. This is the VLESS equivalent of the
        # old SOCKS5 proxy's tested_at field.
        verified_at = entry.get("verified_at")
        tested_ago_min: Optional[float] = None
        if verified_at:
            try:
                t = datetime.fromisoformat(verified_at)
                tested_ago_min = round((datetime.now() - t).total_seconds() / 60, 1)
            except Exception:
                pass

        proxies_out.append({
            "addr": addr,
            "speed": speed,
            "protocol": "vless",
            "alive": not is_dead,
            "success_rate": round(rate * 100, 1) if rate is not None else None,
            "tested_ago_min": tested_ago_min,
            "tested_at": verified_at or "?",
            "country": entry.get("verified_country") or "?",
        })

    # Sort by speed asc (same UX as the old SOCKS5 table — fastest first).
    proxies_out.sort(key=lambda p: (p["speed"] or 99.0))

    return {
        "pool_size": pool_size,
        "min_healthy": min_healthy,
        "healthy": pool_size >= min_healthy,
        "cache_age_min": cache_age_min,
        "last_refresh": last_refresh_iso,
        "active_outbounds": active_outbounds,
        "dead_by_success_rate_count": dead_count,
        "pool_source": "vless",
        "proxies": proxies_out,
    }


@app.get("/admin/proxy-history")
def admin_proxy_history(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Return historical proxy stats (found/removed/timeouts per day/week/month)."""
    _require_token(token)
    try:
        return ProxyManager.get_event_stats()
    except Exception as e:
        return {"error": str(e), "periods": {}, "recent": []}


_proxy_refresh_status = {"running": False, "last_result": None, "started_at": None}

# v1.25 OPS-25: force-stale-all override for deterministic Phase 78 testing.
# When set (by the admin endpoint below), /api/products synthesizes the
# staleAll response regardless of real source freshness until the
# timestamp expires. None → normal behavior.
_FORCE_STALE_ALL_UNTIL: Optional[float] = None

@app.post("/admin/proxy-refresh")
def admin_proxy_refresh(
    background_tasks: BackgroundTasks,
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Trigger a proxy pool refresh in the background."""
    _require_token(token)
    if _proxy_refresh_status["running"]:
        return {"started": False, "message": "Refresh already in progress", "status": _proxy_refresh_status}

    def _do_refresh():
        import time as _t
        _proxy_refresh_status["running"] = True
        _proxy_refresh_status["started_at"] = _t.time()
        try:
            existing = {p["addr"] for p in _proxy_manager._cache.get("proxies", [])}
            n = _proxy_manager.refresh_proxy_list(exclude=existing)
            _proxy_refresh_status["last_result"] = {
                "new_proxies": n,
                "pool_size": _proxy_manager.pool_count(),
                "finished_at": _t.time(),
                "duration_s": round(_t.time() - _proxy_refresh_status["started_at"], 1),
            }
            logger.info(f"[PROXY-REFRESH] Done: {n} new proxies, pool={_proxy_manager.pool_count()}")
        except Exception as e:
            _proxy_refresh_status["last_result"] = {"error": str(e)}
            logger.error(f"[PROXY-REFRESH] Failed: {e}")
        finally:
            _proxy_refresh_status["running"] = False

    background_tasks.add_task(_do_refresh)
    return {"started": True, "message": "Proxy refresh started in background"}


@app.get("/admin/proxy-refresh-status")
def admin_proxy_refresh_status(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Check status of a running proxy refresh."""
    _require_token(token)
    return _proxy_refresh_status


@app.get("/admin/proxy-logs")
def admin_proxy_logs(
    n: int = Query(100, ge=1, le=500),
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Return recent proxy event logs from the JSONL file."""
    _require_token(token)
    events_file = os.path.join(BASE_PROJECT_DIR, "data", "proxy_events.jsonl")
    if not os.path.exists(events_file):
        return {"lines": [], "total": 0}
    try:
        with open(events_file, "r", encoding="utf-8") as f:
            all_lines = f.readlines()
        recent = all_lines[-n:]
        parsed = []
        for line in reversed(recent):
            line = line.strip()
            if line:
                try:
                    parsed.append(json.loads(line))
                except json.JSONDecodeError:
                    parsed.append({"raw": line})
        return {"lines": parsed, "total": len(all_lines)}
    except Exception as e:
        return {"lines": [], "total": 0, "error": str(e)}


# v1.25 OPS-24: force-clear VLESS probe-failure quarantine.
# Use case: upstream VLESS provider glitch marks all nodes dead for 5 min,
# quarantine populates with 200+ hosts, takes 20 min+ to naturally expire
# despite nodes being healthy again. This endpoint gives ops a one-shot
# escape hatch without SSH + file editing.
@app.post("/admin/vless/quarantine/clear")
def admin_vless_quarantine_clear(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Wipe data/pool_quarantine.json. Returns snapshot of prior state."""
    _require_token(token)
    from vless import quarantine
    snap = quarantine.snapshot()
    quarantine.clear_all()
    logger.info(f"[ADMIN] Cleared VLESS quarantine — was {snap['count']} hosts")
    return {
        "cleared_count": snap["count"],
        "previous_hosts": snap["hosts"],
    }


# v1.26 Phase 84.1: read-only quarantine snapshot for operator visibility.
# Lets the admin panel show "X hosts quarantined, Y soft-cooldown, Z hard"
# alongside the pool size + history widgets, so operators can diagnose
# "why is the pool empty" without SSHing into EC2.
@app.get("/admin/vless/quarantine")
def admin_vless_quarantine(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Return the current VLESS quarantine state, grouped by tier.

    Output:
      {
        "count": int,                 # total quarantined
        "by_tier": {
          "soft": int,                #   60s tier (transient, recovers fast)
          "hard": int,                #  20m tier (vpn_detected etc.)
          "repeat_offender": int,     #   4h tier (3+ strikes)
        },
        "by_reason": {<reason>: int}, # distribution of failure reasons
        "entries": [{                 # full per-host detail (limit 200)
           "host_port": str, "reason": str, "fail_count": int,
           "ttl_s": int, "expires_at": float,
           "expires_in_s": float,
        }, ...]
      }
    """
    _require_token(token)
    import time as _t
    from vless import quarantine
    snap = quarantine.snapshot()
    now = _t.time()
    by_tier = {"soft": 0, "hard": 0, "repeat_offender": 0}
    by_reason: dict[str, int] = {}
    entries_out: list[dict] = []
    for host_port, entry in (snap.get("entries") or {}).items():
        if not isinstance(entry, dict):
            continue
        ttl = int(entry.get("ttl_s") or 0)
        if ttl == 0:
            # Legacy entry (no ttl_s field) — infer from expires_at.
            ttl = int(max(0, float(entry.get("expires_at", 0)) - float(entry.get("last_failed_at", 0))))
        if ttl <= quarantine.SOFT_TTL_S:
            tier = "soft"
        elif ttl >= quarantine.REPEAT_OFFENDER_TTL_S:
            tier = "repeat_offender"
        else:
            tier = "hard"
        by_tier[tier] += 1

        reason = str(entry.get("reason") or "unknown")
        by_reason[reason] = by_reason.get(reason, 0) + 1

        entries_out.append({
            "host_port": host_port,
            "reason": reason,
            "fail_count": int(entry.get("fail_count") or 0),
            "tier": tier,
            "ttl_s": ttl,
            "expires_at": float(entry.get("expires_at") or 0),
            "expires_in_s": round(max(0.0, float(entry.get("expires_at") or 0) - now), 1),
        })
    # Sort by soonest-to-expire so the operator sees what's about to clear.
    entries_out.sort(key=lambda e: e["expires_in_s"])
    return {
        "count": snap.get("count", 0),
        "by_tier": by_tier,
        "by_reason": by_reason,
        "entries": entries_out[:200],
    }


# v1.25 OPS-25: force stale-all override for deterministic UX testing.
# Sets a time-limited flag that causes /api/products to return the
# staleAll response (products preserved + banner data) regardless of
# real source freshness. Use case: visual verification of Phase 78
# UX-STALE-01/02 without waiting 15+ min for real staleness.
@app.post("/admin/force-stale-all")
def admin_force_stale_all(
    duration_s: int = Query(600, ge=30, le=3600),
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Set time-limited staleAll override for UX regression testing.

    duration_s clamped to [30, 3600] (30s .. 1h).
    """
    _require_token(token)
    import time as _t
    global _FORCE_STALE_ALL_UNTIL
    _FORCE_STALE_ALL_UNTIL = _t.time() + duration_s
    logger.info(f"[ADMIN] Force-stale-all active for {duration_s}s")
    return {
        "force_stale_until": _FORCE_STALE_ALL_UNTIL,
        "duration_s": duration_s,
    }


@app.post("/admin/force-stale-all/clear")
def admin_force_stale_all_clear(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Clear the force-stale-all override immediately."""
    _require_token(token)
    global _FORCE_STALE_ALL_UNTIL
    was_active = _FORCE_STALE_ALL_UNTIL is not None and _FORCE_STALE_ALL_UNTIL > __import__("time").time()
    _FORCE_STALE_ALL_UNTIL = None
    return {"was_active": was_active, "cleared": True}


@app.post("/admin/test-alert")
def admin_test_alert(
    token: Optional[str] = Header(None, alias="X-Admin-Token"),
):
    """Fire a test admin alert to verify Telegram wiring. Bypasses cooldown."""
    _require_token(token)
    from backend import admin_alerts
    result = admin_alerts.send_admin_alert(
        "test_alert",
        "Test alert from /admin/test-alert — wiring OK ✅",
        force=True,
    )
    return result


# ─── Admin Panel (HTML served from backend/admin.html) ───────────────────────

ADMIN_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "admin.html")


@app.get("/admin")
def admin_panel_page():
    """Serve the admin panel. Accessible from any URL (AWS/localhost).
    HTML lives in backend/admin.html — pure CSS/ES5, no CDN dependencies.
    """
    if os.path.exists(ADMIN_HTML_PATH):
        return FileResponse(
            ADMIN_HTML_PATH,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return HTMLResponse("<h2>admin.html not found next to main.py</h2>", status_code=500)


# ── GitHub Webhook: auto-pull on push ──────────────────────────
import subprocess as _subprocess

@app.post("/api/github-webhook")
async def github_webhook(request: Request):
    """Receive GitHub push webhook, pull latest code, restart if backend changed."""
    body = await request.body()

    # Verify signature if GITHUB_WEBHOOK_SECRET is set
    webhook_secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if webhook_secret:
        sig_header = request.headers.get("x-hub-signature-256", "")
        expected = "sha256=" + hmac.new(
            webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig_header, expected):
            return {"error": "invalid signature"}

    try:
        payload = json.loads(body)
    except Exception:
        return {"error": "invalid json"}

    # Only act on pushes to main
    ref = payload.get("ref", "")
    if ref != "refs/heads/main":
        return {"status": "ignored", "ref": ref}

    # Git pull
    result = _subprocess.run(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd="/home/ubuntu/saleapp",
        capture_output=True, text=True, timeout=30
    )

    # Check if backend files changed
    changed_files = []
    commits = payload.get("commits", [])
    for c in commits:
        changed_files.extend(c.get("modified", []))
        changed_files.extend(c.get("added", []))

    backend_changed = any(
        f.startswith("backend/") or f.startswith("bot/") or f == "config.py"
        for f in changed_files
    )

    # v1.28: the scheduler is a SEPARATE process that imports its own module
    # set (vless/, database/, scrape_*). Restarting only saleapp-backend
    # would leave it running stale code — e.g. a new vless/asn_filter.py
    # would never be imported.
    scheduler_changed = any(
        f.startswith("vless/")
        or f.startswith("database/")
        or f.startswith("scrape_")
        or f == "scheduler_service.py"
        for f in changed_files
    )

    if backend_changed:
        # Restart self after a short delay
        _subprocess.Popen(
            ["sudo", "systemctl", "restart", "saleapp-backend"],
            cwd="/home/ubuntu/saleapp"
        )

    if scheduler_changed:
        _subprocess.Popen(
            ["sudo", "systemctl", "restart", "saleapp-scheduler"],
            cwd="/home/ubuntu/saleapp"
        )

    return {
        "status": "updated",
        "pull_output": (result.stdout + result.stderr)[:1500],
        "backend_restart": backend_changed,
        "scheduler_restart": scheduler_changed,
        "files_changed": len(changed_files)
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000, loop="asyncio")
