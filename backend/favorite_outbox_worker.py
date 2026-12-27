"""Single outbox dispatcher owned by the backend lifecycle; default paused.
No Telegram client is constructed while disabled. Transport is injectable.
"""
import asyncio
import contextlib
import logging
import os
import threading
from . import favorite_outbox as outbox

log = logging.getLogger(__name__)

def push_enabled():
    return os.environ.get("SALEAPP_FAVORITE_PUSH_ENABLED") == "1"

class FavoriteWorker:
    def __init__(self, db_path, send, gate=push_enabled, interval=0.25):
        self.db_path = db_path
        self.send = send
        self.gate = gate
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            if self.stop_event.is_set():
                raise RuntimeError("previous favorite worker is still draining")
            return
        outbox.init_schema(self.db_path)
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="favorite-outbox", daemon=True)
        self.thread.start()
    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
    def _run(self):
        burst = 0
        while not self.stop_event.is_set():
            try:
                result = outbox.dispatch_one(
                    self.db_path, self.send,
                    gate=lambda recipient_id: not self.stop_event.is_set() and self.gate(),
                )
            except Exception:
                # Do not log recipient identity, message, token, or transport detail.
                log.warning("Favorite outbox dispatch error")
                result = 'idle'
            if result == 'idle':
                burst = 0
                self.stop_event.wait(self.interval)
            else:
                burst += 1
                if burst >= 100:
                    burst = 0
                    self.stop_event.wait(0.01)

def _telegram_send(recipient_id, text, event_key):
    # This branch is never called by paused/default installations.
    if not push_enabled():
        raise outbox.DefiniteFailure(retry_after=1)
    token = os.environ.get("TELEGRAM_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise outbox.DefiniteFailure(retry_after=30)
    from telegram import Bot
    from telegram.error import BadRequest, Forbidden, RetryAfter
    from telegram.request import HTTPXRequest
    async def send():
        proxy = os.environ.get("SOCKS5_PROXY", "")
        kwargs = {"request": HTTPXRequest(proxy=proxy, connect_timeout=3,
                                          read_timeout=4)} if proxy else {}
        async with Bot(token, **kwargs) as bot:
            if not push_enabled():
                raise outbox.DefiniteFailure(retry_after=1)
            return await bot.send_message(chat_id=recipient_id, text=text,
                                          disable_web_page_preview=True)
    try:
        result = asyncio.run(send())
    except RetryAfter as exc:
        delay = exc.retry_after
        if hasattr(delay, "total_seconds"):
            delay = delay.total_seconds()
        raise outbox.DefiniteFailure(retry_after=max(1, float(delay))) from None
    except (BadRequest, Forbidden):
        raise outbox.DefiniteFailure(retry_after=30) from None
    # Any timeout/network ambiguity propagates as UNKNOWN, never auto-replayed.
    if not getattr(result, "message_id", None):
        raise RuntimeError("unconfirmed Telegram receipt")
    return outbox.Ack(str(result.message_id))

def install(app, db_path, *, sender=None):
    """Add lifecycle hook and an independent global authorization gate."""
    if getattr(app.state, "favorite_outbox_worker", None) is not None:
        return app.state.favorite_outbox_worker
    worker = FavoriteWorker(db_path, sender or _telegram_send)
    app.state.favorite_push_policy = lambda _recipient_id: push_enabled()
    app.state.favorite_outbox_worker = worker
    def startup():
        outbox.init_schema(db_path)
        if push_enabled():
            worker.start()
        else:
            # Paused startup must not preserve old pending records for a later enable.
            outbox.dispatch_one(db_path, worker.send, gate=lambda _:False, enabled=False)
    # Starlette 1.x has no add_event_handler, so wrap the lifespan (works on old and new).
    previous = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(running_app):
        async with previous(running_app) as state:
            try:
                startup()
            except Exception as exc:
                # The site must open even when the outbox cannot start.
                log.error("Favorite outbox did not start: %s", type(exc).__name__)
            try:
                yield state
            finally:
                worker.stop()

    app.router.lifespan_context = lifespan
    return worker
