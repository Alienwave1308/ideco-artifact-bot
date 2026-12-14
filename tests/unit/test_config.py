import os
from pathlib import Path
import subprocess
import sys

import pytest


def test_catalog_import_does_not_require_messenger_credentials(tmp_path):
    # Isolated subprocess: neither the developer's dotenv nor credentials are read.
    root = Path(__file__).resolve().parents[2]
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import dotenv; dotenv.load_dotenv=lambda: False; "
        "from catalog import db; import config; "
        "assert config.BOT_TOKEN is None; print('ok')"
    )
    result = subprocess.run([sys.executable, "-c", script, str(root)], cwd=tmp_path,
                            env={"PATH": os.defpath}, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_telegram_token_is_validated_when_starting_channel(monkeypatch, value):
    import config

    monkeypatch.setattr(config, "BOT_TOKEN", value)
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        config.require_bot_token()


def test_configured_telegram_token_is_returned_unchanged(monkeypatch):
    import config

    monkeypatch.setattr(config, "BOT_TOKEN", "synthetic-token")
    assert config.require_bot_token() == "synthetic-token"


def test_missing_token_stops_main_before_database_or_channel_start(tmp_path, monkeypatch):
    import asyncio
    import config
    import main

    monkeypatch.setattr(config, "BOT_TOKEN", None)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "must-not-be-created.db"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "must-not-be-created"))
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        asyncio.run(main.main())
    assert list(tmp_path.iterdir()) == []
