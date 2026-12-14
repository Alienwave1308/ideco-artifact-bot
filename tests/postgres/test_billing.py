from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest

from core.billing.contracts import RateCard, TokenLimits, TokenUsage
from core.billing.ledger import Billing, BudgetExceeded, BillingConflict, CallInProgress
from core.contracts import JobRequest, TaskKind
from core.errors import AccessDenied
from core.jobs.service import JobQueue, JobConflict, LeaseLost

pytestmark = pytest.mark.postgres
LIMITS = TokenLimits(input_tokens=10, output_tokens=10)
HASH = sha256(b"Synthetic prompt").hexdigest()


@pytest.fixture
def billing(system):
    admin, core, app, actors = system
    ledger = Billing(core)
    period = ledger.create_period(
        actors[12],
        datetime.now(timezone.utc).date().replace(day=1),
        "UTC",
        parallel_global=20,
        parallel_user=20,
        parallel_organization=20,
    )
    for kind, key in [
        ("global", "global"),
        ("category", "partner"),
        ("organization", str(actors[20].organization_id)),
        ("user", f"{actors[20].organization_id}:{actors[20].user_id}"),
    ]:
        ledger.set_limit(actors[12], period, kind, key, Decimal("1"))
    rate = RateCard(
        id=uuid4(),
        provider="synthetic",
        model="test",
        input_usd=Decimal("0.01"),
        output_usd=Decimal("0.02"),
        cache_read_usd=Decimal("0.001"),
        cache_write_usd=Decimal("0.005"),
    )
    ledger.register_rate(actors[12], rate)
    return ledger, period, rate


def lease_job(system, *, key=None):
    _, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(
        actors[20],
        JobRequest(task_kind=TaskKind.GENERATE, brief="Synthetic"),
        key or uuid4().hex,
    )
    lease = queue.lease(uuid4())
    assert lease.job_id == job.id
    return queue, lease


def balances(system):
    with psycopg.connect(system[0], autocommit=True) as conn:
        return conn.execute(
            "SELECT spent_usd,reserved_usd FROM ideco.budget_accounts ORDER BY id"
        ).fetchall()


def test_reserve_and_settle_every_applicable_account_atomically(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    assert reservation.amount_usd == Decimal("0.30")
    assert set(balances(system)) == {(Decimal("0"), Decimal("0.30"))}
    receipt = ledger.begin(reservation.id, lease)
    cost = ledger.settle(
        receipt,
        TokenUsage(input_tokens=2, output_tokens=3),
        "provider-1",
        "Synthetic reply",
    )
    assert cost == Decimal("0.08")
    assert set(balances(system)) == {(Decimal("0.08"), Decimal("0"))}
    queue.complete(lease, uuid4())


def test_duplicate_reservation_and_settlement_do_not_double_charge(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    attempt = uuid4()
    first = ledger.reserve(lease, attempt, rate.id, LIMITS, HASH)
    assert ledger.reserve(lease, attempt, rate.id, LIMITS, HASH).id == first.id
    receipt = ledger.begin(first.id, lease)
    ledger.settle(
        receipt, TokenUsage(input_tokens=1, output_tokens=1), "provider-1", "reply"
    )
    ledger.settle(
        receipt, TokenUsage(input_tokens=1, output_tokens=1), "provider-1", "reply"
    )
    assert set(balances(system)) == {(Decimal("0.03"), Decimal("0"))}
    with pytest.raises(BillingConflict):
        ledger.settle(
            receipt, TokenUsage(input_tokens=2, output_tokens=1), "provider-1", "reply"
        )


def test_changed_attempt_payload_is_rejected(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    attempt = uuid4()
    ledger.reserve(lease, attempt, rate.id, LIMITS, HASH)
    with pytest.raises(BillingConflict):
        ledger.reserve(lease, attempt, rate.id, LIMITS, "0" * 64)


def test_parallel_reservations_cannot_overspend_global_or_user_quota(system, billing):
    ledger, _, rate = billing
    leases = [lease_job(system)[1] for _ in range(8)]

    def reserve(lease):
        try:
            return ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
        except BudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, leases))
    assert len([r for r in results if r]) == 3
    assert set(balances(system)) == {(Decimal("0"), Decimal("0.90"))}


def test_missing_quota_fails_closed_without_partial_holds(system, billing):
    ledger, _, rate = billing
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute("DELETE FROM ideco.budget_accounts WHERE kind='user'")
    _, lease = lease_job(system)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    assert set(balances(system)) == {(Decimal("0"), Decimal("0"))}


def test_timeout_and_expired_lease_keep_holds_and_block_automatic_retry(
    system, billing
):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    receipt = ledger.begin(reservation.id, lease)
    ledger.mark_uncertain(receipt, "provider_timeout")
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s",
            (lease.job_id,),
        )
    assert queue.lease(uuid4()) is None
    assert queue.get(system[3][20], lease.job_id).status.value == "needs_reconciliation"
    assert set(balances(system)) == {(Decimal("0"), Decimal("0.30"))}
    with pytest.raises(JobConflict):
        queue.resume(system[3][12], lease.job_id)
    ledger.reconcile(
        system[3][12],
        reservation.id,
        usage=TokenUsage(input_tokens=1, output_tokens=1),
        provider_request_id="billing-proof",
        reference="checked bill",
    )
    queue.resume(system[3][12], lease.job_id)
    new = queue.lease(uuid4())
    assert new.token != lease.token


def test_expired_undispatched_attempt_can_be_released_and_retried(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s",
            (lease.job_id,),
        )
    assert queue.lease(uuid4()).token != lease.token
    assert set(balances(system)) == {(Decimal("0"), Decimal("0"))}


def test_cancel_inflight_does_not_make_call_free(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    receipt = ledger.begin(reservation.id, lease)
    queue.cancel(system[3][20], lease.job_id)
    assert set(balances(system)) == {(Decimal("0"), Decimal("0.30"))}
    ledger.settle(
        receipt,
        TokenUsage(input_tokens=2, output_tokens=3),
        "late-reply",
        "not delivered",
    )
    assert set(balances(system)) == {(Decimal("0.08"), Decimal("0"))}
    with pytest.raises(LeaseLost):
        queue.complete(lease, uuid4())


def test_actual_overrun_is_recorded_and_blocks_further_calls(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    receipt = ledger.begin(reservation.id, lease)
    assert ledger.settle(
        receipt, TokenUsage(input_tokens=100, output_tokens=100), "overrun", "reply"
    ) == Decimal("3")
    assert set(balances(system)) == {(Decimal("3"), Decimal("0"))}
    with pytest.raises(BudgetExceeded):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)


def test_eighty_percent_alert_is_deduplicated_in_transactional_outbox(system, billing):
    ledger, period, rate = billing
    _, lease = lease_job(system)
    for _ in range(3):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    with psycopg.connect(system[0], autocommit=True) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM ideco.outbox_events WHERE kind='budget_threshold'"
            ).fetchone()[0]
            == 4
        )


def test_non_admin_cannot_reconfigure_budget_or_reconcile(system, billing):
    ledger, period, rate = billing
    for actor in [system[3][20], system[3][10]]:
        with pytest.raises(AccessDenied):
            ledger.set_limit(actor, period, "global", "global", Decimal("100"))
        with pytest.raises(AccessDenied):
            ledger.register_rate(actor, rate)
        with pytest.raises(AccessDenied):
            ledger.reconcile(actor, uuid4(), usage=None, reference="claim")


def test_limit_cannot_be_lowered_below_committed_exposure(system, billing):
    ledger, period, rate = billing
    _, lease = lease_job(system)
    ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    with pytest.raises(BillingConflict):
        ledger.set_limit(system[3][12], period, "global", "global", Decimal("0.1"))


def test_dispatch_is_single_use_and_unknown_calls_cannot_be_released(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.begin(reservation.id, lease)
    with pytest.raises(CallInProgress):
        ledger.begin(reservation.id, lease)
    with pytest.raises(BillingConflict):
        ledger.release(reservation.id, lease)


def test_runtime_cannot_read_other_tenants_billing_or_cached_output(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    reservation = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    with system[2].session(system[3][30]) as conn:
        assert (
            conn.execute(
                "SELECT count(*) AS n FROM ideco.budget_reservations"
            ).fetchone()["n"]
            == 0
        )
        assert (
            conn.execute("SELECT count(*) AS n FROM ideco.budget_accounts").fetchone()[
                "n"
            ]
            == 0
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM ideco.provider_outputs")


def test_uncertain_call_blocks_new_attempt_in_same_job(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.mark_uncertain(ledger.begin(hold.id, lease), "timeout")
    with pytest.raises(CallInProgress):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)


def test_proven_unbilled_call_releases_hold_and_audits_reconciliation(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.mark_uncertain(ledger.begin(hold.id, lease), "timeout")
    queue.fail(lease, "timeout", retryable=True)
    ledger.reconcile(
        system[3][12],
        hold.id,
        usage=None,
        reference="Provider billing export confirms no charge",
    )
    queue.resume(system[3][12], lease.job_id)
    assert queue.lease(uuid4()) is not None
    assert all(r == 0 for s, r in balances(system))


def test_parallel_cap_retains_unknown_calls(system, billing):
    ledger, period, rate = billing
    first = lease_job(system)[1]
    second = lease_job(system)[1]
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.budget_periods SET parallel_global=1 WHERE id=%s", (period,)
        )
    hold = ledger.reserve(first, uuid4(), rate.id, LIMITS, HASH)
    ledger.begin(hold.id, first)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(second, uuid4(), rate.id, LIMITS, HASH)


def test_tariff_and_usage_are_immutable(system, billing):
    ledger, _, rate = billing
    with pytest.raises(BillingConflict):
        ledger.register_rate(
            system[3][12], rate.model_copy(update={"input_usd": Decimal("1")})
        )
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.settle(
        ledger.begin(hold.id, lease),
        TokenUsage(cache_read_tokens=2, cache_write_tokens=3),
        "cached",
        "reply",
    )
    assert all(s == Decimal("0.017") for s, r in balances(system))
    with psycopg.connect(system[0], autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE ideco.provider_usage SET cost_usd=0")


def test_month_uses_local_calendar_bounds_and_late_spend_keeps_original_period(
    system, billing
):
    ledger, period, rate = billing
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    receipt = ledger.begin(hold.id, lease)
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.budget_periods SET starts_at=starts_at-interval '2 months',ends_at=ends_at-interval '2 months' WHERE id=%s",
            (period,),
        )
    ledger.settle(receipt, TokenUsage(input_tokens=1), "late", "reply")
    assert all(s == Decimal("0.01") for s, r in balances(system))
    from datetime import date

    new = ledger.create_period(system[3][12], date(2030, 3, 1), "America/New_York")
    with psycopg.connect(system[0], autocommit=True) as conn:
        hours = conn.execute(
            "SELECT extract(epoch from (ends_at-starts_at))/3600 FROM ideco.budget_periods WHERE id=%s",
            (new,),
        ).fetchone()[0]
    assert hours == 743


def test_cancel_releases_only_undispatched_hold(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    queue.cancel(system[3][20], lease.job_id)
    assert all(r == 0 for s, r in balances(system))


def test_reserve_category_is_admin_only_and_job_call_limit_is_durable(system, billing):
    ledger, period, rate = billing
    actors = system[3]
    queue = JobQueue(system[1])
    request = JobRequest(task_kind=TaskKind.GENERATE, brief="Internal test")
    with pytest.raises(AccessDenied):
        queue.create(actors[20], request, "forbidden", budget_category="reserve")
    ledger.set_limit(actors[12], period, "category", "partner", Decimal("0"))
    ledger.set_limit(actors[12], period, "category", "reserve", Decimal("1"))
    ledger.set_limit(
        actors[12],
        period,
        "user",
        f"{actors[12].organization_id}:{actors[12].user_id}",
        Decimal("1"),
    )
    queue.create(
        actors[12], request, "admin-test", budget_category="reserve", max_api_calls=1
    )
    lease = queue.lease(uuid4())
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.release(hold.id, lease)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)


def test_runtime_rejects_cross_membership_in_coordinator_role(system):
    from db.postgres import UnsafeDatabaseRole

    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute("GRANT ideco_core TO ideco_app")
    try:
        with pytest.raises(UnsafeDatabaseRole):
            with system[2].connect():
                pass
    finally:
        with psycopg.connect(system[0], autocommit=True) as conn:
            conn.execute("REVOKE ideco_core FROM ideco_app")


@pytest.mark.parametrize("limited", ["global", "category", "organization", "user"])
def test_each_budget_scope_independently_rejects_without_partial_update(
    system, billing, limited
):
    ledger, period, rate = billing
    actor = system[3][20]
    keys = {
        "global": "global",
        "category": "partner",
        "organization": str(actor.organization_id),
        "user": f"{actor.organization_id}:{actor.user_id}",
    }
    for kind, key in keys.items():
        ledger.set_limit(system[3][12], period, kind, key, Decimal("10"))
    # Category allocations must remain covered while lowering the global budget.
    if limited == "global":
        ledger.set_limit(system[3][12], period, "category", "partner", Decimal("0.2"))
    ledger.set_limit(system[3][12], period, limited, keys[limited], Decimal("0.2"))
    _, lease = lease_job(system)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    assert all(s == r == 0 for s, r in balances(system))


def test_concurrent_duplicate_settlement_charges_once(system, billing):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    receipt = ledger.begin(hold.id, lease)

    def settle(_):
        return ledger.settle(
            receipt, TokenUsage(input_tokens=1), "same-receipt", "reply"
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(settle, range(4))) == [Decimal("0.01")] * 4
    assert all(s == Decimal("0.01") and r == 0 for s, r in balances(system))


def test_provider_receipt_cannot_be_charged_twice_or_release_second_hold(
    system, billing
):
    ledger, _, rate = billing
    for n in range(2):
        _, lease = lease_job(system)
        hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
        receipt = ledger.begin(hold.id, lease)
        if n == 0:
            ledger.settle(receipt, TokenUsage(input_tokens=1), "duplicate", "reply")
        else:
            with pytest.raises(BillingConflict):
                ledger.settle(receipt, TokenUsage(input_tokens=1), "duplicate", "reply")
    assert all(
        s == Decimal("0.01") and r == Decimal("0.3") for s, r in balances(system)
    )


def test_lowering_limit_emits_threshold_for_existing_exposure(system, billing):
    ledger, period, rate = billing
    _, lease = lease_job(system)
    ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.set_limit(system[3][12], period, "category", "partner", Decimal("0.35"))
    with psycopg.connect(system[0], autocommit=True) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM ideco.outbox_events WHERE kind='budget_threshold'"
            ).fetchone()[0]
            == 1
        )


def test_reconciled_bill_without_reply_cannot_be_returned_as_cached_generation(
    system, billing
):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.mark_uncertain(ledger.begin(hold.id, lease), "timeout")
    ledger.reconcile(
        system[3][12],
        hold.id,
        usage=TokenUsage(input_tokens=1),
        provider_request_id="bill-only",
        reference="billing export without result",
    )
    with pytest.raises(BillingConflict):
        ledger.cached(hold.id, lease)


def test_admin_can_finalize_reconciled_job_after_owner_revocation(system, billing):
    ledger, _, rate = billing
    queue, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.mark_uncertain(ledger.begin(hold.id, lease), "timeout")
    queue.fail(lease, "timeout")
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.memberships SET active=false WHERE user_id=%s",
            (lease.principal.user_id,),
        )
    ledger.reconcile(system[3][12], hold.id, usage=None, reference="confirmed unbilled")
    assert queue.resume(system[3][12], lease.job_id).value == "cancelled"
    assert queue.lease(uuid4()) is None


def test_application_cannot_read_worker_or_dispatch_credentials_even_for_own_job(
    system, billing
):
    ledger, _, rate = billing
    _, lease = lease_job(system)
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.begin(hold.id, lease)
    for query in [
        "SELECT lease_token FROM ideco.job_steps",
        "SELECT receipt_token FROM ideco.budget_reservations",
    ]:
        with system[2].session(system[3][20]) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(query)
