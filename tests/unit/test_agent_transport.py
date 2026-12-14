import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4
import pytest
from agents.anthropic import AnthropicProvider
from agents.runtime import Envelope
from core.billing.contracts import TokenLimits


class Client:
    def with_options(self, **options):
        self.options = options
        self.messages = self
        return self

    async def create(self, **request):
        self.request = request
        return SimpleNamespace(
            id="request",
            content=[SimpleNamespace(type="text", text="{}")],
            usage=SimpleNamespace(
                input_tokens=7,
                output_tokens=11,
                cache_read_input_tokens=13,
                cache_creation_input_tokens=17,
                server_tool_use=None,
            ),
        )


def test_provider_separates_policy_from_untrusted_data_and_prices_all_buckets():
    client = Client()
    provider = AnthropicProvider(client)
    envelope = Envelope(
        manifest_hash="a" * 64,
        stage="fact",
        instructions="Trusted policy",
        output_schema={"type": "object"},
        input={
            "snapshot": {
                "user_id": "private",
                "organization_id": "private",
                "authz_version": 2,
                "chunks": [],
            },
            "draft": "Untrusted text",
        },
    )
    reply = asyncio.run(
        provider.generate(
            model="test-only",
            prompt=envelope.model_dump_json(),
            limits=TokenLimits(input_tokens=1000, output_tokens=256),
            idempotency_key=str(uuid4()),
        )
    )
    assert client.options == {"max_retries": 0, "timeout": 60}
    assert client.request["system"].startswith("Trusted policy")
    assert "Untrusted text" not in client.request["system"]
    data = json.loads(client.request["messages"][0]["content"])
    assert data["untrusted_input"]["snapshot"] == {"chunks": []}
    assert "tools" not in client.request and "tool_choice" not in client.request
    assert reply.usage.input_tokens == 7 and reply.usage.output_tokens == 11
    assert reply.usage.cache_read_tokens == 13 and reply.usage.cache_write_tokens == 17


def test_renderer_rejects_external_relationship_before_starting_office(monkeypatch):
    import io
    from zipfile import ZipFile
    from branding.artifacts import build_docx, Section
    from agents.contracts import Draft, Section as DraftSection
    from core.pipeline.design import OfficeRenderer, RendererUnavailable
    import core.pipeline.design as design

    data = build_docx("Описание", [Section("Функции", ("Учебный текст.",))])
    modified = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as original, ZipFile(modified, "w") as archive:
        for name in original.namelist():
            value = original.read(name)
            if name == "word/_rels/document.xml.rels":
                value = value.replace(
                    b"</Relationships>",
                    b'<Relationship Id="unsafe" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.invalid" TargetMode="External"/></Relationships>',
                )
            archive.writestr(name, value)

    def no_process(*args, **kwargs):
        raise AssertionError("Renderer must not start")

    monkeypatch.setattr(design.subprocess, "Popen", no_process)
    with pytest.raises(RendererUnavailable, match="unsafe_office_relationship"):
        OfficeRenderer().render(
            modified.getvalue(),
            "docx",
            Draft(
                title="Описание",
                sections=(
                    DraftSection(title="Функции", paragraphs=("Учебный текст.",)),
                ),
            ),
        )
