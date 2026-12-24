from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    test_db = tmp_path / "test_seller_fifo.db"
    monkeypatch.setenv("SELLER_DB_PATH", str(test_db))
    return test_db


@pytest.fixture()
def client(db_path: Path):
    with TestClient(app) as test_client:
        yield test_client
