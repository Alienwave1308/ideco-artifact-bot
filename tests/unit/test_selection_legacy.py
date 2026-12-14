import asyncio

import pytest


@pytest.mark.parametrize("raw,expected", [
    ("A:1, K:3; a:5 k:9", ([1, 5], [3, 9])),
    ("NONE", ([], [])),
    ("unexpected words", ([], [])),
])
def test_selection_recovers_document_ids_without_network(raw, expected):
    from ai.assistant import _parse_selection

    assert _parse_selection(raw) == expected


def test_ai_without_key_returns_unavailable_without_api_call(monkeypatch):
    import config
    from ai.assistant import ask, select_for_builder

    monkeypatch.setattr(config, "CLAUDE_API_KEY", None)
    result = asyncio.run(ask("Synthetic question"))
    assert result.found_context is False
    assert result.sources == []
    assert "не настроен" in result.text
    assert asyncio.run(select_for_builder("Synthetic brief")) == []
