"""One dispatch per durable attempt. Adapters MUST disable automatic paid retries.

Provider adapters enforce token bounds, normalize disjoint input buckets, and
reject unpriced tools/search/media charges. This gateway is text-only.
"""

from hashlib import sha256
from pydantic import Field
from core.contracts import Contract
from core.billing.contracts import TokenUsage, TokenLimits


class ProviderReply(Contract):
    text: str = Field(max_length=10000000)
    request_id: str = Field(min_length=1, max_length=256)
    usage: TokenUsage


class Gateway:
    def __init__(self, ledger, providers, *, data_policy):
        if not callable(data_policy):
            raise ValueError("Explicit outbound data policy required")
        self.ledger, self.providers, self.data_policy = (
            ledger,
            dict(providers),
            data_policy,
        )

    async def generate(self, lease, attempt_id, rate_id, prompt, limits):
        if (
            not isinstance(prompt, str)
            or len(prompt) > 1000000
            or not isinstance(limits, TokenLimits)
        ):
            raise ValueError("Bounded text prompt required")
        rate = self.ledger.rate(rate_id)
        provider = self.providers.get(rate.provider)
        if provider is None:
            raise ValueError("Provider not configured")
        # Policy must revalidate current source access and external disclosure rules.
        self.data_policy(lease, rate, prompt)
        reservation = self.ledger.reserve(
            lease, attempt_id, rate_id, limits, sha256(prompt.encode()).hexdigest()
        )
        if reservation.status == "settled":
            return self.ledger.cached(reservation.id, lease)
        receipt = self.ledger.begin(reservation.id, lease)
        try:
            reply = await provider.generate(
                model=rate.model,
                prompt=prompt,
                limits=limits,
                idempotency_key=str(attempt_id),
            )
            if not isinstance(reply, ProviderReply):
                raise ValueError("Validated provider reply required")
            self.ledger.settle(receipt, reply.usage, reply.request_id, reply.text)
        except BaseException:
            # Cancellation, timeout and unknown provider billing all retain the hold.
            self.ledger.mark_uncertain(receipt, "provider_outcome_unknown")
            raise
        # A late reply still costs money, but may not be delivered under an expired lease.
        return self.ledger.cached(reservation.id, lease)
