"""The outbox hook must start on the installed FastAPI/Starlette and never block the site."""
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import favorite_outbox, favorite_outbox_worker


def _app():
    app = FastAPI()
    app.get("/ping")(lambda: {"ok": True})
    return app


def test_paused_hook_creates_schema_and_sends_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("SALEAPP_FAVORITE_PUSH_ENABLED", raising=False)
    db, sent, app = str(tmp_path / "a.db"), [], _app()
    worker = favorite_outbox_worker.install(app, db, sender=lambda *a: sent.append(a))
    with TestClient(app) as client:
        assert client.get("/ping").json() == {"ok": True}
        assert worker.thread is None
    assert sent == []
    assert sqlite3.connect(db).execute("select count(*) from sqlite_master").fetchone()[0] > 0


def test_enabled_worker_starts_and_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("SALEAPP_FAVORITE_PUSH_ENABLED", "1")
    app = _app()
    worker = favorite_outbox_worker.install(app, str(tmp_path / "a.db"), sender=lambda *a: None)
    with TestClient(app):
        assert worker.thread.is_alive()
    assert not worker.thread.is_alive()


def test_broken_outbox_does_not_take_the_site_down(tmp_path, monkeypatch):
    def broken(_path):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(favorite_outbox, "init_schema", broken)
    app = _app()
    favorite_outbox_worker.install(app, str(tmp_path / "a.db"))
    with TestClient(app) as client:
        assert client.get("/ping").status_code == 200
