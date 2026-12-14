"""Internal counter changes shared by queue recovery and the billing ledger."""

from core.coordination import event

OPEN_STATES = ("reserved", "in_flight", "pending_reconciliation")


def financial_lock(conn):
    conn.execute("SELECT pg_advisory_xact_lock(480142002)")


def release_reserved(conn, reservation):
    financial_lock(conn)
    if reservation["status"] != "reserved":
        raise ValueError("Only undispatched reservations may be released")
    accounts = conn.execute(
        """SELECT a.* FROM ideco.budget_accounts a JOIN ideco.reservation_accounts r ON r.account_id=a.id
        WHERE r.reservation_id=%s ORDER BY a.id FOR UPDATE OF a""",
        (reservation["id"],),
    ).fetchall()
    for account in accounts:
        conn.execute(
            "UPDATE ideco.budget_accounts SET reserved_usd=reserved_usd-%s WHERE id=%s",
            (reservation["amount_usd"], account["id"]),
        )
    conn.execute(
        "UPDATE ideco.budget_reservations SET status='released',settled_at=clock_timestamp() WHERE id=%s",
        (reservation["id"],),
    )


def recover_calls(conn, job_id):
    """Caller holds the job lock. Unknown calls remain charged against capacity."""
    financial_lock(conn)
    rows = conn.execute(
        "SELECT * FROM ideco.budget_reservations WHERE job_id=%s AND status=ANY(%s) ORDER BY id FOR UPDATE",
        (job_id, list(OPEN_STATES)),
    ).fetchall()
    pending = False
    for row in rows:
        if row["status"] == "reserved":
            release_reserved(conn, row)
        else:
            pending = True
            conn.execute(
                "UPDATE ideco.budget_reservations SET status='pending_reconciliation' WHERE id=%s",
                (row["id"],),
            )
            event(
                conn,
                job_id,
                "reconciliation_required",
                f"reconcile:{row['id']}",
                {"reservation_id": str(row["id"])},
            )
    return pending


def has_open_calls(conn, job_id):
    return conn.execute(
        "SELECT EXISTS(SELECT FROM ideco.budget_reservations WHERE job_id=%s AND status=ANY(%s)) AS v",
        (job_id, list(OPEN_STATES)),
    ).fetchone()["v"]
