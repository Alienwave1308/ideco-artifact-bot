"""Trusted composition only. No environment reads, network or subscription on import."""

from integrations.channels.telegram import TelegramAdapter
from integrations.channels.max import MaxAdapter, webhook


async def prepare_telegram(bot, service, expected_bot_id):
    """The caller supplies a credentialled SDK bot; identity must match first."""
    adapter = TelegramAdapter(service, expected_bot_id)
    await adapter.verify(bot)
    return adapter.router()


async def prepare_max(api, service, expected_bot_id, webhook_secret):
    """The caller mounts this app behind its approved HTTPS ingress, separately."""
    adapter = MaxAdapter(service, api, expected_bot_id)
    await adapter.verify()
    return webhook(adapter, webhook_secret)
