from app.database import begin_immediate, connect_db


class GenerationBudgetExceeded(ValueError):
    pass


def generation_summary(post_id: int, budget_micro_usd: int) -> dict:
    _amount(budget_micro_usd)
    with connect_db() as connection:
        row = connection.execute(
            """SELECT COUNT(*),
                      COALESCE(SUM(charged_micro_usd), 0),
                      COALESCE(SUM(CASE WHEN charged_micro_usd IS NULL
                          THEN reserved_micro_usd ELSE 0 END), 0),
                      COALESCE(SUM(status = 'reserved'), 0),
                      COALESCE(SUM(status = 'uncertain'), 0)
               FROM generation_usage WHERE post_id = ?""",
            (post_id,),
        ).fetchone()
    count, spent, reserved, pending, uncertain = row
    return {
        "post_id": post_id,
        "currency": "USD",
        "budget_micro_usd": budget_micro_usd,
        "spent_micro_usd": spent,
        "reserved_micro_usd": reserved,
        "remaining_micro_usd": max(0, budget_micro_usd - spent - reserved),
        "generation_count": count,
        "pending_count": pending,
        "uncertain_count": uncertain,
    }


def _amount(value: int) -> None:
    if type(value) is not int or not 0 <= value <= 999_999_999_999:
        raise ValueError("Cost must be a non-negative integer of at most 12 digits.")


def reserve_generation(
    post_id: int, provider: str, maximum_micro_usd: int, budget_micro_usd: int,
) -> int:
    """Reserve a trusted provider's maximum cost before any external request."""
    _amount(maximum_micro_usd)
    _amount(budget_micro_usd)
    if not provider.strip():
        raise ValueError("Provider is required.")
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            if connection.execute("SELECT id FROM posts WHERE id = ?", (post_id,)).fetchone() is None:
                raise LookupError("Post not found.")
            used = connection.execute(
                """SELECT COALESCE(SUM(COALESCE(charged_micro_usd, reserved_micro_usd)), 0)
                   FROM generation_usage WHERE post_id = ?""", (post_id,),
            ).fetchone()[0]
            # Zero-cost templates remain available even if a budget was lowered.
            if maximum_micro_usd and used + maximum_micro_usd > budget_micro_usd:
                raise GenerationBudgetExceeded("Article generation budget would be exceeded.")
            cursor = connection.execute(
                """INSERT INTO generation_usage (post_id, provider, reserved_micro_usd)
                   VALUES (?, ?, ?)""", (post_id, provider, maximum_micro_usd),
            )
            return cursor.lastrowid


def finish_generation(usage_id: int, *, actual_micro_usd: int | None = None) -> None:
    """Unknown outcomes retain their full reservation, including after a crash."""
    if actual_micro_usd is not None:
        _amount(actual_micro_usd)
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            row = connection.execute(
                "SELECT reserved_micro_usd, status, charged_micro_usd FROM generation_usage WHERE id = ?",
                (usage_id,),
            ).fetchone()
            if row is None:
                raise LookupError("Generation usage not found.")
            maximum, status, charged = row
            target_status = "uncertain" if actual_micro_usd is None else "completed"
            if status != "reserved":
                if status == target_status and charged == actual_micro_usd:
                    return
                raise ValueError("Generation usage is already finalized.")
            if actual_micro_usd is not None and actual_micro_usd > maximum:
                raise ValueError("Actual cost exceeds the reserved maximum.")
            connection.execute(
                """UPDATE generation_usage SET status = ?, charged_micro_usd = ?,
                   finished_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (target_status, actual_micro_usd, usage_id),
            )
