import json
from contextlib import nullcontext

from app.database import begin_immediate, connect_db


def recover_stale_generations(post_id: int | None = None, *, connection=None) -> int:
    """Expire abandoned rows after 15 minutes; unknown paid costs stay held."""
    owns_transaction = connection is None
    with connect_db() if owns_transaction else nullcontext(connection) as connection:
        with connection if owns_transaction else nullcontext():
            if owns_transaction:
                begin_immediate(connection)
            rows = connection.execute(
                """SELECT id, provider, pricing_snapshot FROM generation_usage
                   WHERE status = 'reserved' AND julianday(created_at) <= julianday('now', '-15 minutes')
                     AND (? IS NULL OR post_id = ?)""", (post_id, post_id),
            ).fetchall()
            for usage_id, provider, snapshot in rows:
                pricing = json.loads(snapshot) if snapshot else {}
                free = provider == "template" or pricing.get("mode") == "free"
                connection.execute(
                    """UPDATE generation_usage SET status = ?, charged_micro_usd = ?,
                       generation_outcome = 'failed', cost_basis = ?, finished_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND status = 'reserved'""",
                    ("completed" if free else "uncertain", 0 if free else None,
                     "free_tier" if free else "unknown", usage_id),
                )
            return len(rows)


def reconcile_generation_cost(usage_id: int, actual_micro_usd: int, reason: str) -> None:
    """Operator-only recovery using checked provider billing, never a timeout guess."""
    if type(usage_id) is not int or usage_id <= 0:
        raise ValueError("A positive generation attempt ID is required.")
    if type(actual_micro_usd) is not int or not 0 <= actual_micro_usd <= 999_999_999_999:
        raise ValueError("Invalid verified cost.")
    if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 500:
        raise ValueError("A billing evidence note of 10–500 characters is required.")
    reason = reason.strip()
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            recover_stale_generations(connection=connection)
            previous = connection.execute(
                "SELECT charged_micro_usd, reason FROM generation_cost_reconciliations WHERE usage_id = ?", (usage_id,),
            ).fetchone()
            if previous is not None:
                if previous != (actual_micro_usd, reason):
                    raise RuntimeError("Generation already has a different billing reconciliation.")
                return
            row = connection.execute("SELECT status FROM generation_usage WHERE id = ?", (usage_id,)).fetchone()
            if row is None:
                raise LookupError("Generation attempt not found.")
            if row[0] != "uncertain":
                raise RuntimeError("Only uncertain generation costs can be reconciled.")
            connection.execute(
                "INSERT INTO generation_cost_reconciliations (usage_id, charged_micro_usd, reason) VALUES (?, ?, ?)",
                (usage_id, actual_micro_usd, reason),
            )
            connection.execute(
                "UPDATE generation_usage SET status = 'completed', charged_micro_usd = ?, "
                "cost_basis = 'operator_verified' WHERE id = ?", (actual_micro_usd, usage_id),
            )
