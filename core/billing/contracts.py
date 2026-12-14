"""Amounts are USD per token, not per million tokens. Tariffs are versioned."""

from decimal import Decimal
from uuid import UUID
from pydantic import Field
from core.contracts import Contract


class TokenLimits(Contract):
    input_tokens: int = Field(ge=0, le=10000000)
    output_tokens: int = Field(ge=0, le=10000000)


class TokenUsage(Contract):
    # Input buckets are disjoint; adapters must normalize provider semantics.
    input_tokens: int = Field(default=0, ge=0, le=1000000000)
    output_tokens: int = Field(default=0, ge=0, le=1000000000)
    cache_read_tokens: int = Field(default=0, ge=0, le=1000000000)
    cache_write_tokens: int = Field(default=0, ge=0, le=1000000000)


class RateCard(Contract):
    id: UUID
    provider: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    model: str = Field(min_length=1, max_length=128)
    input_usd: Decimal = Field(ge=0, le=100, decimal_places=12)
    output_usd: Decimal = Field(ge=0, le=100, decimal_places=12)
    cache_read_usd: Decimal = Field(default=Decimal(0), ge=0, le=100, decimal_places=12)
    cache_write_usd: Decimal = Field(
        default=Decimal(0), ge=0, le=100, decimal_places=12
    )
    request_usd: Decimal = Field(default=Decimal(0), ge=0, le=100000, decimal_places=12)

    def estimate(self, limits):
        return (
            max(self.input_usd, self.cache_read_usd, self.cache_write_usd)
            * limits.input_tokens
            + self.output_usd * limits.output_tokens
            + self.request_usd
        )

    def cost(self, usage):
        return (
            usage.input_tokens * self.input_usd
            + usage.output_tokens * self.output_usd
            + usage.cache_read_tokens * self.cache_read_usd
            + usage.cache_write_tokens * self.cache_write_usd
            + self.request_usd
        )


class Reservation(Contract):
    id: UUID
    amount_usd: Decimal
    status: str


class Receipt(Contract):
    reservation_id: UUID
    token: UUID = Field(repr=False)
