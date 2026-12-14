"""Tests use synthetic data only and cannot open network connections."""

import socket

import pytest


def pytest_addoption(parser):
    parser.addoption("--require-postgres", action="store_true", help="Fail if PostgreSQL test binaries are missing")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Network access is forbidden in the test suite")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    import config
    from catalog import db

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "catalog.db"))
    monkeypatch.setattr(config, "CLAUDE_API_KEY", None)
    db.init_db()
    return db
