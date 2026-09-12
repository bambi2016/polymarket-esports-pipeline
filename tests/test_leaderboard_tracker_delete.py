import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.utils import database
from src.utils.database import Database
from webapp.routers import leaderboard_tracker


@pytest.fixture
def tracker_db(tmp_path, monkeypatch):
    monkeypatch.setitem(database.cfg["storage"], "path", str(tmp_path / "main.db"))
    monkeypatch.setattr(leaderboard_tracker, "ADMIN_DB_PATH", str(tmp_path / "admin.db"))
    db = Database()
    db.upsert_leaderboard_trackers([
        {"proxy_wallet": wallet, "data_date": day}
        for wallet in ("0xaaa", "0xbbb")
        for day in ("2026-09-10", "2026-09-11")
    ])
    assert db.add_followed_account({"proxy_wallet": "0xaaa", "status": "enabled"})
    return db


def snapshot(db, table):
    with sqlite3.connect(db.db_path) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()


def client():
    app = FastAPI()
    app.include_router(leaderboard_tracker.router)
    return TestClient(app)


def test_delete_route_uses_main_db_and_preserves_unselected_and_follows(tracker_db, tmp_path):
    followed = snapshot(tracker_db, "followed_accounts")
    response = client().request("DELETE", "/api/leaderboard-tracker/rows", json={"rows": [
        {"proxy_wallet": "0xaaa", "data_date": "2026-09-11"},
        {"proxy_wallet": "0xbbb", "data_date": "2026-09-10"},
    ]})
    assert response.status_code == 200
    assert response.json()["data"]["deleted"] == 2
    assert tracker_db.list_leaderboard_tracker_wallet_dates() == [
        {"proxy_wallet": "0xaaa", "data_date": "2026-09-10"},
        {"proxy_wallet": "0xbbb", "data_date": "2026-09-11"},
    ]
    assert snapshot(tracker_db, "followed_accounts") == followed
    assert not (tmp_path / "admin.db").exists()


@pytest.mark.parametrize("payload,status", [
    ({"rows": []}, 400),
    ({"rows": [{"proxy_wallet": "0xaaa"}]}, 422),
])
def test_rejected_request_does_not_delete(tracker_db, payload, status):
    before = snapshot(tracker_db, "leaderboard_trackers")
    response = client().request("DELETE", "/api/leaderboard-tracker/rows", json=payload)
    assert response.status_code == status
    assert snapshot(tracker_db, "leaderboard_trackers") == before


def test_duplicate_and_missing_keys_are_idempotent(tracker_db):
    keys = [(" 0xAAA ", "2026-09-11"), ("0xaaa", "2026-09-11"), ("0xmissing", "2026-09-11")]
    assert tracker_db.delete_leaderboard_trackers_by_keys(keys) == 1
    assert tracker_db.delete_leaderboard_trackers_by_keys(keys) == 0
    assert tracker_db.delete_leaderboard_trackers_by_keys([]) == 0
    assert len(tracker_db.list_leaderboard_tracker_wallet_dates()) == 3


def test_failure_rolls_back_entire_batch_and_returns_error(tracker_db):
    before = snapshot(tracker_db, "leaderboard_trackers")
    followed = snapshot(tracker_db, "followed_accounts")
    with sqlite3.connect(tracker_db.db_path) as conn:
        conn.execute("""CREATE TRIGGER reject_delete BEFORE DELETE ON leaderboard_trackers
            WHEN OLD.proxy_wallet = '0xbbb'
            BEGIN SELECT RAISE(ABORT, 'forced failure'); END""")
    response = client().request("DELETE", "/api/leaderboard-tracker/rows", json={"rows": [
        {"proxy_wallet": "0xaaa", "data_date": "2026-09-11"},
        {"proxy_wallet": "0xbbb", "data_date": "2026-09-11"},
    ]})
    assert response.status_code == 500
    assert response.json()["code"] == 1
    assert snapshot(tracker_db, "leaderboard_trackers") == before
    assert snapshot(tracker_db, "followed_accounts") == followed
