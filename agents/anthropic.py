"""Text-only Claude adapter. Credentials remain with the gateway, never stage agents."""

from agents.runtime import Envelope
from core.billing.gateway import ProviderReply
from core.billing.contracts import TokenUsage


class AnthropicProvider:
    def __init__(self, client):
        self.client = client.with_options(max_retries=0, timeout=60)

    @classmethod
    def from_key(cls, key):
        if not key:
            raise ValueError("Explicit provider credential required")
        from anthropic import AsyncAnthropic

        return cls(
            AsyncAnthropic(
                api_key=key,
                max_retries=0,
                timeout=60,
                base_url="https://api.anthropic.com",
            )
        )

    async def generate(self, *, model, prompt, limits, idempotency_key):
        envelope = Envelope.model_validate_json(prompt)
        if envelope.kind != "ideco-stage-v1":
            raise ValueError("Unsupported stage envelope")
        import json
        from copy import deepcopy

        outbound = deepcopy(envelope.input)
        for field in ["user_id", "organization_id", "authz_version"]:
            outbound.get("snapshot", {}).pop(field, None)
        response = await self.client.messages.create(
            model=model,
            max_tokens=limits.output_tokens,
            system=envelope.instructions
            + "\nRequired output schema:\n"
            + json.dumps(envelope.output_schema, ensure_ascii=False),
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(
                        {"untrusted_input": outbound}, ensure_ascii=False
                    ),
                }
            ],
            extra_headers={"Idempotency-Key": idempotency_key},
        )
        usage = response.usage
        tool_usage = getattr(usage, "server_tool_use", None)
        if tool_usage and any(v for v in tool_usage.model_dump().values()):
            raise ValueError("Unpriced tool usage")
        if any(block.type != "text" for block in response.content):
            raise ValueError("Only priced text output is allowed")
        actual = TokenUsage(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
        )
        return ProviderReply(
            text="".join(b.text for b in response.content),
            request_id=response.id,
            usage=actual,
        )
