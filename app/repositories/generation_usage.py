from app.database import begin_immediate, connect_db


class GenerationBudgetExceeded(ValueError):
    pass


class GenerationAttemptLimitExceeded(ValueError):
    pass


def generation_summary(
    post_id: int,
    budget_micro_usd: int,
    *,
    max_ai_attempts: int = 10,
) -> dict:
    _amount(budget_micro_usd)
    if (
        type(max_ai_attempts) is not int
        or not 1 <= max_ai_attempts <= 1000
    ):
        raise ValueError("AI attempt limit must be an integer from 1 to 1000.")

    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT COUNT(*),
                   COALESCE(SUM(charged_micro_usd), 0),
                   COALESCE(SUM(
                       CASE WHEN charged_micro_usd IS NULL
                       THEN reserved_micro_usd ELSE 0 END
                   ), 0),
                   COALESCE(SUM(status = 'reserved'), 0),
                   COALESCE(SUM(status = 'uncertain'), 0),
                   SUM(input_tokens),
                   SUM(output_tokens),
                   SUM(thinking_tokens),
                   COALESCE(SUM(input_tokens IS NOT NULL
                       OR output_tokens IS NOT NULL OR thinking_tokens IS NOT NULL), 0),
                   COALESCE(SUM(
                       provider LIKE 'gemini:%'
                       AND input_tokens IS NULL
                       AND output_tokens IS NULL AND thinking_tokens IS NULL
                   ), 0),
                   COALESCE(SUM(provider GLOB 'gemini:*'), 0)
            FROM generation_usage
            WHERE post_id = ?
            """,
            (post_id,),
        ).fetchone()

    (
        count, spent, reserved, pending, uncertain,
        input_tokens, output_tokens, thinking_tokens,
        reported, missing, ai_used,
    ) = row

    return {
        "post_id": post_id,
        "currency": "USD",
        "budget_micro_usd": budget_micro_usd,
        "spent_micro_usd": spent,
        "reserved_micro_usd": reserved,
        "remaining_micro_usd": max(
            0, budget_micro_usd - spent - reserved
        ),
        "generation_count": count,
        "pending_count": pending,
        "uncertain_count": uncertain,
        "ai_attempts": {
            "used": ai_used,
            "limit": max_ai_attempts,
            "remaining": max(0, max_ai_attempts - ai_used),
        },
        "token_usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thinking_tokens": thinking_tokens,
            "reported_generations": reported,
            "missing_generations": missing,
        },
    }


def _amount(value: int) -> None:
    if type(value) is not int or not 0 <= value <= 999_999_999_999:
        raise ValueError("Cost must be a non-negative integer of at most 12 digits.")


def reserve_generation(
    post_id: int,
    provider: str,
    maximum_micro_usd: int,
    budget_micro_usd: int,
    *,
    max_ai_attempts: int = 10,
) -> int:
    """Reserve a trusted provider's maximum cost before any external request."""
    _amount(maximum_micro_usd)
    _amount(budget_micro_usd)
    if (
        type(max_ai_attempts) is not int
        or not 1 <= max_ai_attempts <= 1000
    ):
        raise ValueError("AI attempt limit must be an integer from 1 to 1000.")
    if not provider.strip():
        raise ValueError("Provider is required.")
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            if connection.execute("SELECT id FROM posts WHERE id = ?", (post_id,)).fetchone() is None:
                raise LookupError("Post not found.")
            if provider.startswith("gemini:"):
                attempts = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM generation_usage
                    WHERE post_id = ?
                      AND provider GLOB 'gemini:*'
                    """,
                    (post_id,),
                ).fetchone()[0]

                if attempts >= max_ai_attempts:
                    raise GenerationAttemptLimitExceeded(
                        "AI generation attempt limit reached for this article."
                    )
            used = connection.execute(
                """SELECT COALESCE(SUM(COALESCE(charged_micro_usd, reserved_micro_usd)), 0)
                   FROM generation_usage WHERE post_id = ?""", (post_id,),
            ).fetchone()[0]
            # Zero-cost templates remain available even if a budget was lowered.
            if maximum_micro_usd and used + maximum_micro_usd > budget_micro_usd:
                raise GenerationBudgetExceeded("Article generation budget would be exceeded.")
            cursor = connection.execute(
                """INSERT INTO generation_usage
                   (post_id, provider, reserved_micro_usd, generation_outcome)
                   VALUES (?, ?, ?, 'pending')""", (post_id, provider, maximum_micro_usd),
            )
            return cursor.lastrowid


def finish_generation(
    usage_id: int,
    *,
    actual_micro_usd: int | None = None,
    token_usage: tuple[int | None, int | None, int | None] | None = None,
    generation_outcome: str = "unknown",
) -> None:
    if generation_outcome not in {
        "unknown", "saved", "rejected", "truncated", "invalid_response", "failed"
    }:
        raise ValueError("Invalid generation outcome.")
    if actual_micro_usd is not None:
        _amount(actual_micro_usd)

    if token_usage is not None:
        if (
            type(token_usage) is not tuple
            or len(token_usage) != 3
            or any(
                value is not None and (
                    type(value) is not int
                    or not 0 <= value <= 1_000_000_000
                )
                for value in token_usage
            )
        ):
            raise ValueError("Invalid token usage.")

    tokens = token_usage if token_usage is not None else (None, None, None)

    with connect_db() as connection:
        with connection:
            begin_immediate(connection)

            row = connection.execute(
                """
                SELECT reserved_micro_usd, status, charged_micro_usd,
                       input_tokens, output_tokens, thinking_tokens, generation_outcome
                FROM generation_usage
                WHERE id = ?
                """,
                (usage_id,),
            ).fetchone()

            if row is None:
                raise LookupError("Generation usage not found.")

            maximum, status, charged, *stored_tokens, stored_outcome = row
            target_status = (
                "uncertain"
                if actual_micro_usd is None
                else "completed"
            )

            if status != "reserved":
                if (
                    status == target_status
                    and charged == actual_micro_usd
                    and tuple(stored_tokens) == tokens
                    and stored_outcome == generation_outcome
                ):
                    return
                raise ValueError("Generation usage is already finalized.")

            if (
                actual_micro_usd is not None
                and actual_micro_usd > maximum
            ):
                raise ValueError(
                    "Actual cost exceeds the reserved maximum."
                )

            connection.execute(
                """
                UPDATE generation_usage
                SET status = ?,
                    charged_micro_usd = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    thinking_tokens = ?,
                    generation_outcome = ?,
                    finished_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    target_status,
                    actual_micro_usd,
                    *tokens,
                    generation_outcome,
                    usage_id,
                ),
            )

def list_generation_usage(
    post_id: int,
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[dict]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError(
            "Limit must be 1–100 and offset must be non-negative."
        )

    columns = (
        "id", "provider", "status", "created_at", "finished_at",
        "reserved_micro_usd", "charged_micro_usd",
        "input_tokens", "output_tokens", "thinking_tokens",
        "generation_outcome",
    )

    with connect_db() as connection:
        rows = connection.execute(
            f"""
            SELECT {", ".join(columns)}
            FROM generation_usage
            WHERE post_id = ?
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (post_id, limit, offset),
        ).fetchall()

    return [
        dict(zip(columns, row))
        for row in rows
    ]
