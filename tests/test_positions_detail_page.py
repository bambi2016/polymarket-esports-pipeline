import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from webapp.main import app


def test_positions_detail_page_renders():
    with TestClient(app) as client:
        resp = client.get(
            "/positions-management/detail?wallet=0x1234567890abcdef1234567890abcdef12345678&user_name=Alice"
        )

    assert resp.status_code == 200
    assert "持仓详情" in resp.text
    assert "0x1234567890abcdef1234567890abcdef12345678" in resp.text
    assert '<aside class="sidebar"' not in resp.text
