import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str | None = os.getenv("BOT_TOKEN")
ADMIN_IDS: list[int] = [
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()
]
PROXY_URL: str | None = os.getenv("PROXY_URL")
ARTIFACTS_DIR: str = os.getenv("ARTIFACTS_DIR", "/mnt/data/artifacts")
DB_PATH: str = os.getenv("DB_PATH", "/mnt/data/catalog.db")

MAX_BOT_TOKEN: str | None = os.getenv("MAX_BOT_TOKEN")
MAX_ADMIN_IDS: list[int] = [
    int(x.strip()) for x in os.getenv("MAX_ADMIN_IDS", "").split(",") if x.strip()
]

CLAUDE_API_KEY: str | None = os.getenv("CLAUDE_API_KEY")
AI_ENABLED: bool = os.getenv("AI_ENABLED", "true").lower() == "true"


def require_bot_token() -> str:
    """Validate Telegram credentials at channel startup, not during core imports."""
    if not BOT_TOKEN or not BOT_TOKEN.strip():
        raise RuntimeError("BOT_TOKEN is required to start Telegram")
    return BOT_TOKEN
