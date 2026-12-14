import asyncio
from uuid import uuid4
import pytest
from core.billing.gateway import Gateway, ProviderReply
from core.billing.contracts import TokenUsage
from core.billing.ledger import BudgetExceeded, CallInProgress
from core.errors import AccessDenied
from tests.postgres.test_billing import billing, lease_job, LIMITS, balances

pytestmark = pytest.mark.postgres


class Provider:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def generate(self, *, model, prompt, limits, idempotency_key):
        self.calls += 1
        if self.fail:
            raise TimeoutError("secret provider payload must not be persisted")
        return ProviderReply(
            text="Synthetic reply",
            request_id="fake-receipt",
            usage=TokenUsage(input_tokens=2, output_tokens=3),
        )


def test_gateway_reserves_settles_and_reuses_cached_attempt(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    provider = Provider()
    gateway = Gateway(ledger, {"synthetic": provider}, data_policy=lambda *args: None)
    attempt = uuid4()
    for _ in range(2):
        assert (
            asyncio.run(
                gateway.generate(lease, attempt, rate.id, "Synthetic prompt", LIMITS)
            )
            == "Synthetic reply"
        )
    assert provider.calls == 1
    assert {str(s) for s, r in balances(system)} == {"0.080000000000"}


def test_policy_denial_prevents_provider_and_reservation(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    provider = Provider()

    def deny(*args):
        raise AccessDenied()

    gateway = Gateway(ledger, {"synthetic": provider}, data_policy=deny)
    with pytest.raises(AccessDenied):
        asyncio.run(gateway.generate(lease, uuid4(), rate.id, "private", LIMITS))
    assert provider.calls == 0
    assert all(r == 0 for s, r in balances(system))


def test_timeout_never_repeats_dispatched_attempt(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    provider = Provider(fail=True)
    gateway = Gateway(ledger, {"synthetic": provider}, data_policy=lambda *args: None)
    attempt = uuid4()
    with pytest.raises(TimeoutError):
        asyncio.run(gateway.generate(lease, attempt, rate.id, "prompt", LIMITS))
    with pytest.raises(CallInProgress):
        asyncio.run(gateway.generate(lease, attempt, rate.id, "prompt", LIMITS))
    assert provider.calls == 1
    assert all(r > 0 for s, r in balances(system))


def test_exhausted_budget_prevents_actual_provider_call(system, billing):
    from decimal import Decimal

    ledger, period, rate = billing
    ledger.set_limit(system[3][12], period, "category", "partner", Decimal("0.1"))
    _, lease = lease_job(system)
    provider = Provider()
    gateway = Gateway(ledger, {"synthetic": provider}, data_policy=lambda *args: None)
    with pytest.raises(BudgetExceeded):
        asyncio.run(gateway.generate(lease, uuid4(), rate.id, "prompt", LIMITS))
    assert provider.calls == 0


def test_restart_after_saved_reply_reuses_durable_output_without_second_call(
    system, billing
):
    import psycopg
    from core.billing.ledger import Billing

    ledger, _, rate = billing
    queue, lease = lease_job(system)
    provider = Provider()
    attempt = uuid4()
    assert (
        asyncio.run(
            Gateway(
                ledger, {"synthetic": provider}, data_policy=lambda *a: None
            ).generate(lease, attempt, rate.id, "prompt", LIMITS)
        )
        == "Synthetic reply"
    )
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
            (lease.step_id,),
        )
    new_lease = queue.lease(uuid4())
    restarted = Gateway(
        Billing(system[1]), {"synthetic": provider}, data_policy=lambda *a: None
    )
    assert (
        asyncio.run(restarted.generate(new_lease, attempt, rate.id, "prompt", LIMITS))
        == "Synthetic reply"
    )
    assert provider.calls == 1


def test_late_reply_is_accounted_but_not_delivered_after_lease_expiry(system, billing):
    import psycopg
    from core.jobs.runtime import LeaseLost

    ledger, _, rate = billing
    _, lease = lease_job(system)

    class LateProvider(Provider):
        async def generate(self, **kwargs):
            with psycopg.connect(system[0], autocommit=True) as conn:
                conn.execute(
                    "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                    (lease.step_id,),
                )
            return await super().generate(**kwargs)

    provider = LateProvider()
    gateway = Gateway(ledger, {"synthetic": provider}, data_policy=lambda *a: None)
    with pytest.raises(LeaseLost):
        asyncio.run(gateway.generate(lease, uuid4(), rate.id, "prompt", LIMITS))
    assert provider.calls == 1
    assert all(s > 0 and r == 0 for s, r in balances(system))
