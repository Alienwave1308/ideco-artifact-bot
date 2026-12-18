"""Trusted coordinator ledger. Every state change commits before provider dispatch."""

from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
import re
from uuid import uuid4
from zoneinfo import ZoneInfo
from psycopg.types.json import Jsonb
from core.billing.contracts import (
    RateCard,
    TokenLimits,
    TokenUsage,
    Reservation,
    Receipt,
)
from core.coordination import canonical, event, require_actor, transaction
from core.finance import OPEN_STATES, financial_lock, release_reserved
from core.jobs.runtime import lock_job, lock_lease


class BillingConflict(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    def __init__(self, message, *, code="budget_exceeded"):
        super().__init__(message)
        self.code = code


class CallInProgress(BillingConflict):
    pass


def _rate(row):
    return RateCard.model_validate_json(canonical(row["rates"]))


def _reservation(row):
    return Reservation(id=row["id"], amount_usd=row["amount_usd"], status=row["status"])


class Billing:
    def __init__(self, database):
        if database.role != "ideco_core":
            raise ValueError("Billing requires ideco_core")
        self.db = database

    def create_period(
        self,
        admin,
        month,
        timezone,
        *,
        parallel_global=10,
        parallel_user=1,
        parallel_organization=3,
    ):
        if month.day != 1 or any(
            type(n) is not int or not 1 <= n <= 1000
            for n in (parallel_global, parallel_user, parallel_organization)
        ):
            raise ValueError("Invalid calendar period or concurrency limits")
        tz = ZoneInfo(timezone)
        start = datetime.combine(month, time(), tz)
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
        with transaction(self.db) as conn:
            require_actor(conn, admin, admin=True)
            ident = uuid4()
            conn.execute(
                """INSERT INTO ideco.budget_periods(id,month,timezone,starts_at,ends_at,parallel_global,parallel_user,parallel_organization)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ident,
                    month,
                    timezone,
                    start,
                    end,
                    parallel_global,
                    parallel_user,
                    parallel_organization,
                ),
            )
            return ident

    def set_limit(self, admin, period, kind, key, amount):
        if (
            kind not in {"global", "category", "organization", "user"}
            or not isinstance(amount, Decimal)
            or not amount.is_finite()
            or amount < 0
            or amount > Decimal("1000000000000")
            or amount.as_tuple().exponent < -12
            or not isinstance(key, str)
            or not 1 <= len(key) <= 128
            or (kind == "global" and key != "global")
            or (kind == "category" and key not in {"ideco", "partner", "reserve"})
        ):
            raise ValueError("Invalid budget account")
        with transaction(self.db) as conn:
            require_actor(conn, admin, admin=True)
            financial_lock(conn)
            old = conn.execute(
                "SELECT * FROM ideco.budget_accounts WHERE period_id=%s AND kind=%s AND account_key=%s FOR UPDATE",
                (period, kind, key),
            ).fetchone()
            if old and old["spent_usd"] + old["reserved_usd"] > amount:
                raise BillingConflict("Limit below committed exposure")
            global_row = conn.execute(
                "SELECT limit_usd FROM ideco.budget_accounts WHERE period_id=%s AND kind='global'",
                (period,),
            ).fetchone()
            categories = conn.execute(
                "SELECT coalesce(sum(limit_usd),0) AS n FROM ideco.budget_accounts WHERE period_id=%s AND kind='category'",
                (period,),
            ).fetchone()["n"]
            if kind == "category" and (
                not global_row
                or categories - (old["limit_usd"] if old else 0) + amount
                > global_row["limit_usd"]
            ):
                raise BillingConflict("Category allocations exceed global limit")
            if kind == "global" and amount < categories:
                raise BillingConflict("Global limit below category allocations")
            updated = conn.execute(
                """INSERT INTO ideco.budget_accounts(id,period_id,kind,account_key,limit_usd) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(period_id,kind,account_key) DO UPDATE SET limit_usd=excluded.limit_usd RETURNING *""",
                (uuid4(), period, kind, key, amount),
            ).fetchone()
            self._threshold(
                conn, updated, updated["spent_usd"] + updated["reserved_usd"]
            )
            event(
                conn,
                period,
                "budget_configured",
                f"limit:{uuid4()}",
                {"kind": kind, "key": key, "limit_usd": str(amount)},
            )

    def register_rate(self, admin, rate):
        if not isinstance(rate, RateCard):
            raise ValueError("Validated tariff required")
        with transaction(self.db) as conn:
            require_actor(conn, admin, admin=True)
            old = conn.execute(
                "SELECT * FROM ideco.rate_cards WHERE id=%s", (rate.id,)
            ).fetchone()
            if old:
                if _rate(old) != rate:
                    raise BillingConflict("Tariff version is immutable")
                return
            conn.execute(
                "INSERT INTO ideco.rate_cards(id,provider,model,rates) VALUES (%s,%s,%s,%s)",
                (
                    rate.id,
                    rate.provider,
                    rate.model,
                    Jsonb(rate.model_dump(mode="json")),
                ),
            )

    def rate(self, rate_id):
        with transaction(self.db) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.rate_cards WHERE id=%s", (rate_id,)
            ).fetchone()
            if not row:
                raise BillingConflict("Unknown tariff")
            return _rate(row)

    def reserve(self, lease, attempt_id, rate_id, limits, request_hash):
        if not isinstance(limits, TokenLimits) or not re.fullmatch(
            "[0-9a-f]{64}", request_hash
        ):
            raise ValueError("Invalid call bounds")
        fingerprint = sha256(
            canonical(
                {
                    "job": str(lease.job_id),
                    "step": str(lease.step_id),
                    "rate": str(rate_id),
                    "limits": limits.model_dump(),
                    "request": request_hash,
                }
            ).encode()
        ).hexdigest()
        with transaction(self.db) as conn:
            job, _ = lock_lease(conn, lease)
            financial_lock(conn)
            old = conn.execute(
                "SELECT * FROM ideco.budget_reservations WHERE attempt_id=%s",
                (attempt_id,),
            ).fetchone()
            if old:
                if old["request_hash"] != fingerprint:
                    raise BillingConflict(
                        "Attempt already belongs to a different request"
                    )
                return _reservation(old)
            if conn.execute(
                "SELECT 1 FROM ideco.budget_reservations WHERE job_id=%s AND status IN ('in_flight','pending_reconciliation')",
                (job["id"],),
            ).fetchone():
                raise CallInProgress("Previous dispatch must be resolved first")
            calls = conn.execute(
                "SELECT count(*) AS n FROM ideco.budget_reservations WHERE job_id=%s",
                (job["id"],),
            ).fetchone()["n"]
            if calls >= job["max_api_calls"]:
                raise BudgetExceeded("Job call limit reached", code="job_call_limit")
            rate_row = conn.execute(
                "SELECT * FROM ideco.rate_cards WHERE id=%s", (rate_id,)
            ).fetchone()
            if not rate_row:
                raise BillingConflict("Unknown tariff")
            amount = _rate(rate_row).estimate(limits)
            period = conn.execute(
                "SELECT * FROM ideco.budget_periods WHERE starts_at<=clock_timestamp() AND ends_at>clock_timestamp()"
            ).fetchone()
            if not period:
                raise BudgetExceeded("No active budget period", code="budget_period_missing")
            counts = conn.execute(
                """SELECT count(*) AS total,count(*) FILTER(WHERE j.user_id=%s AND j.organization_id=%s) AS usr,
                count(*) FILTER(WHERE j.organization_id=%s) AS org FROM ideco.budget_reservations r
                JOIN ideco.jobs j ON j.id=r.job_id WHERE r.status=ANY(%s)""",
                (
                    job["user_id"],
                    job["organization_id"],
                    job["organization_id"],
                    list(OPEN_STATES),
                ),
            ).fetchone()
            if (
                counts["total"] >= period["parallel_global"]
                or counts["usr"] >= period["parallel_user"]
                or counts["org"] >= period["parallel_organization"]
            ):
                raise BudgetExceeded("API concurrency limit reached", code="api_capacity_busy")
            keys = [
                ("global", "global"),
                ("category", job["budget_category"]),
                ("user", f"{job['organization_id']}:{job['user_id']}"),
            ]
            if lease.principal.organization_kind.value == "partner":
                keys.append(("organization", str(job["organization_id"])))
            accounts = []
            for kind, key in keys:
                row = conn.execute(
                    "SELECT * FROM ideco.budget_accounts WHERE period_id=%s AND kind=%s AND account_key=%s",
                    (period["id"], kind, key),
                ).fetchone()
                if (
                    not row
                    or row["spent_usd"] + row["reserved_usd"] + amount
                    > row["limit_usd"]
                ):
                    raise BudgetExceeded("Budget unavailable")
                accounts.append(row)
            ident = uuid4()
            conn.execute(
                """INSERT INTO ideco.budget_reservations(id,attempt_id,job_id,step_id,period_id,rate_id,request_hash,limits,amount_usd,status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'reserved')""",
                (
                    ident,
                    attempt_id,
                    job["id"],
                    lease.step_id,
                    period["id"],
                    rate_id,
                    fingerprint,
                    Jsonb(limits.model_dump()),
                    amount,
                ),
            )
            for account in sorted(accounts, key=lambda a: a["id"]):
                conn.execute(
                    "INSERT INTO ideco.reservation_accounts(reservation_id,account_id) VALUES (%s,%s)",
                    (ident, account["id"]),
                )
                conn.execute(
                    "UPDATE ideco.budget_accounts SET reserved_usd=reserved_usd+%s WHERE id=%s",
                    (amount, account["id"]),
                )
                self._threshold(
                    conn,
                    account,
                    account["spent_usd"] + account["reserved_usd"] + amount,
                )
            return Reservation(id=ident, amount_usd=amount, status="reserved")

    @staticmethod
    def _threshold(conn, account, exposure):
        if account["limit_usd"] > 0 and exposure >= account["limit_usd"] * Decimal(
            "0.8"
        ):
            event(
                conn,
                account["id"],
                "budget_threshold",
                f"threshold:{account['id']}",
                {
                    "period_id": str(account["period_id"]),
                    "kind": account["kind"],
                    "key": account["account_key"],
                },
            )

    @staticmethod
    def _locked(conn, reservation_id, lease=None):
        probe = conn.execute(
            "SELECT job_id FROM ideco.budget_reservations WHERE id=%s",
            (reservation_id,),
        ).fetchone()
        if not probe:
            raise BillingConflict("Reservation unavailable")
        if lease:
            if probe["job_id"] != lease.job_id:
                raise BillingConflict("Reservation unavailable")
            lock_lease(conn, lease)
        else:
            lock_job(conn, probe["job_id"])
        row = conn.execute(
            "SELECT * FROM ideco.budget_reservations WHERE id=%s FOR UPDATE",
            (reservation_id,),
        ).fetchone()
        if lease and row["step_id"] != lease.step_id:
            raise BillingConflict("Reservation unavailable")
        return row

    def begin(self, reservation_id, lease):
        with transaction(self.db) as conn:
            row = self._locked(conn, reservation_id, lease)
            if row["status"] != "reserved":
                raise CallInProgress("Attempt already dispatched or closed")
            token = uuid4()
            conn.execute(
                "UPDATE ideco.budget_reservations SET status='in_flight',receipt_token=%s,dispatched_at=clock_timestamp() WHERE id=%s",
                (token, reservation_id),
            )
            return Receipt(reservation_id=reservation_id, token=token)

    def release(self, reservation_id, lease):
        with transaction(self.db) as conn:
            row = self._locked(conn, reservation_id, lease)
            if row["status"] != "reserved":
                raise BillingConflict("Dispatched calls require reconciliation")
            release_reserved(conn, row)

    def mark_uncertain(self, receipt, code):
        if not re.fullmatch("[a-z0-9_]{1,64}", code):
            raise ValueError("Safe error code required")
        with transaction(self.db) as conn:
            row = self._locked(conn, receipt.reservation_id)
            self._receipt(row, receipt)
            if row["status"] == "settled":
                return
            if row["status"] not in {"in_flight", "pending_reconciliation"}:
                raise BillingConflict("Call is closed")
            conn.execute(
                "UPDATE ideco.budget_reservations SET status='pending_reconciliation',error_code=%s WHERE id=%s",
                (code, row["id"]),
            )
            event(
                conn,
                row["job_id"],
                "reconciliation_required",
                f"reconcile:{row['id']}",
                {"reservation_id": str(row["id"])},
            )

    @staticmethod
    def _receipt(row, receipt):
        if row["receipt_token"] is None or row["receipt_token"] != receipt.token:
            raise BillingConflict("Receipt unavailable")

    def settle(self, receipt, usage, provider_request_id, response_text):
        with transaction(self.db) as conn:
            row = self._locked(conn, receipt.reservation_id)
            self._receipt(row, receipt)
            return self._settle(conn, row, usage, provider_request_id, response_text)

    def _settle(self, conn, row, usage, provider_request_id, response_text):
        if (
            not isinstance(usage, TokenUsage)
            or not isinstance(provider_request_id, str)
            or not 1 <= len(provider_request_id) <= 256
            or not isinstance(response_text, str)
            or len(response_text) > 10000000
        ):
            raise ValueError("Invalid provider receipt")
        old = conn.execute(
            "SELECT u.*,o.content FROM ideco.provider_usage u JOIN ideco.provider_outputs o USING(reservation_id) WHERE reservation_id=%s",
            (row["id"],),
        ).fetchone()
        if old:
            if (
                old["usage"] != usage.model_dump()
                or old["provider_request_id"] != provider_request_id
                or old["content"] != response_text
            ):
                raise BillingConflict("Settlement is immutable")
            return old["cost_usd"]
        if row["status"] not in {"in_flight", "pending_reconciliation"}:
            raise BillingConflict("Call not dispatched")
        financial_lock(conn)
        rate = _rate(
            conn.execute(
                "SELECT * FROM ideco.rate_cards WHERE id=%s", (row["rate_id"],)
            ).fetchone()
        )
        if conn.execute(
            "SELECT 1 FROM ideco.provider_usage WHERE provider=%s AND provider_request_id=%s",
            (rate.provider, provider_request_id),
        ).fetchone():
            raise BillingConflict("Provider receipt already accounted for")
        cost = rate.cost(usage)
        accounts = conn.execute(
            """SELECT a.* FROM ideco.budget_accounts a JOIN ideco.reservation_accounts r ON r.account_id=a.id
            WHERE r.reservation_id=%s ORDER BY a.id FOR UPDATE OF a""",
            (row["id"],),
        ).fetchall()
        for account in accounts:
            conn.execute(
                "UPDATE ideco.budget_accounts SET reserved_usd=reserved_usd-%s,spent_usd=spent_usd+%s WHERE id=%s",
                (row["amount_usd"], cost, account["id"]),
            )
            self._threshold(
                conn,
                account,
                account["spent_usd"]
                + account["reserved_usd"]
                - row["amount_usd"]
                + cost,
            )
        conn.execute(
            "INSERT INTO ideco.provider_usage(reservation_id,provider,provider_request_id,usage,cost_usd) VALUES (%s,%s,%s,%s,%s)",
            (
                row["id"],
                rate.provider,
                provider_request_id,
                Jsonb(usage.model_dump()),
                cost,
            ),
        )
        conn.execute(
            "INSERT INTO ideco.provider_outputs(reservation_id,content) VALUES (%s,%s)",
            (row["id"], response_text),
        )
        conn.execute(
            "UPDATE ideco.budget_reservations SET status='settled',error_code=NULL,settled_at=clock_timestamp() WHERE id=%s",
            (row["id"],),
        )
        event(
            conn,
            row["job_id"],
            "usage_recorded",
            f"usage:{row['id']}",
            {"reservation_id": str(row["id"]), "cost_usd": str(cost)},
        )
        if cost > row["amount_usd"]:
            event(
                conn,
                row["job_id"],
                "budget_overrun",
                f"overrun:{row['id']}",
                {"cost_usd": str(cost), "reserved_usd": str(row["amount_usd"])},
            )
        return cost

    def cached(self, reservation_id, lease):
        with transaction(self.db) as conn:
            row = self._locked(conn, reservation_id, lease)
            if row["status"] != "settled":
                raise CallInProgress("Attempt not settled")
            if row["error_code"] == "output_unavailable":
                raise BillingConflict(
                    "Usage reconciled without a recoverable provider reply"
                )
            return conn.execute(
                "SELECT content FROM ideco.provider_outputs WHERE reservation_id=%s",
                (reservation_id,),
            ).fetchone()["content"]

    def reconcile(
        self, admin, reservation_id, *, usage, reference, provider_request_id=None
    ):
        if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 1000:
            raise ValueError("Billing evidence reference required")
        with transaction(self.db) as conn:
            require_actor(conn, admin, admin=True)
            row = self._locked(conn, reservation_id)
            if row["status"] != "pending_reconciliation":
                raise BillingConflict("Call is not pending reconciliation")
            if usage is None:
                # Explicit administrator evidence of no charge, never a timeout heuristic.
                row["status"] = "reserved"
                release_reserved(conn, row)
            else:
                self._settle(conn, row, usage, provider_request_id, "")
                conn.execute(
                    "UPDATE ideco.budget_reservations SET error_code='output_unavailable' WHERE id=%s",
                    (reservation_id,),
                )
            conn.execute(
                "UPDATE ideco.budget_reservations SET reconciliation_reference=%s WHERE id=%s",
                (reference, reservation_id),
            )
            event(
                conn,
                row["job_id"],
                "call_reconciled",
                f"reconciled:{reservation_id}",
                {"reference": reference, "admin_id": str(admin.user_id)},
            )
