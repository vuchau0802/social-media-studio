import json
import sqlite3
from dataclasses import asdict
from contextlib import nullcontext

from app.config import GeminiBillingSettings
from app.database import begin_immediate, connect_db
from app.generators.costs import calculate_gemini_cost
from app.generators.gemini import GeminiTokenUsage
from app.repositories.generation_recovery import recover_stale_generations
from app.repositories.variants import insert_variants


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

    recover_stale_generations(post_id)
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
                       OR output_tokens IS NOT NULL OR thinking_tokens IS NOT NULL
                       OR total_tokens IS NOT NULL OR cached_input_tokens IS NOT NULL
                       OR tool_input_tokens IS NOT NULL), 0),
                   COALESCE(SUM(
                       provider LIKE 'gemini:%'
                       AND input_tokens IS NULL
                       AND output_tokens IS NULL AND thinking_tokens IS NULL
                       AND total_tokens IS NULL AND cached_input_tokens IS NULL
                       AND tool_input_tokens IS NULL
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
    billing_settings: GeminiBillingSettings | None = None,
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
    snapshot = None
    if billing_settings is not None:
        if billing_settings.mode not in {"free", "paid"}:
            raise ValueError("Invalid billing mode.")
        if billing_settings.request_reservation_micro_usd != maximum_micro_usd:
            raise ValueError("Billing reservation does not match the request.")
        if billing_settings.pricing_model and provider != f"gemini:{billing_settings.pricing_model}":
            raise ValueError("Pricing model does not match the provider.")
        snapshot = json.dumps(asdict(billing_settings), sort_keys=True)
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            recover_stale_generations(post_id, connection=connection)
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
                   (post_id, provider, reserved_micro_usd, generation_outcome, pricing_snapshot)
                   VALUES (?, ?, ?, 'pending', ?)""", (post_id, provider, maximum_micro_usd, snapshot),
            )
            return cursor.lastrowid


def finish_generation(
    usage_id: int,
    *,
    actual_micro_usd: int | None = None,
    token_usage: tuple[int | None, int | None, int | None] | None = None,
    generation_outcome: str = "unknown",
    usage_metadata: GeminiTokenUsage | None = None,
    cost_excluded: bool = False,
    connection=None,
) -> None:
    if type(cost_excluded) is not bool:
        raise ValueError("Invalid no-cost evidence.")
    if cost_excluded and (actual_micro_usd != 0 or usage_metadata is not None or generation_outcome != "failed"):
        raise ValueError("No-cost evidence requires a failed generation without a token report.")
    if generation_outcome not in {
        "unknown", "saved", "rejected", "truncated", "invalid_response", "failed"
    }:
        raise ValueError("Invalid generation outcome.")
    if actual_micro_usd is not None:
        _amount(actual_micro_usd)

    extra_tokens = (None, None, None)
    metadata_valid = False
    if usage_metadata is not None:
        reported_tokens = (
            usage_metadata.input_tokens, usage_metadata.output_tokens, usage_metadata.thinking_tokens,
        )
        if token_usage is not None and reported_tokens != token_usage:
            raise ValueError("Token report does not match usage metadata.")
        token_usage = reported_tokens
        extra_tokens = (
            usage_metadata.total_tokens, usage_metadata.cached_input_tokens, usage_metadata.tool_input_tokens,
        )
        if type(usage_metadata.metadata_valid) is not bool or any(
            value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000)
            for value in extra_tokens
        ):
            raise ValueError("Invalid usage metadata.")
        metadata_valid = usage_metadata.metadata_valid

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

    owns_transaction = connection is None
    with connect_db() if owns_transaction else nullcontext(connection) as connection:
        with connection if owns_transaction else nullcontext():
            if owns_transaction:
                begin_immediate(connection)

            row = connection.execute(
                """
                SELECT reserved_micro_usd, status, charged_micro_usd,
                       input_tokens, output_tokens, thinking_tokens, generation_outcome,
                       total_tokens, cached_input_tokens, tool_input_tokens,
                       usage_metadata_valid, pricing_snapshot, cost_basis
                FROM generation_usage
                WHERE id = ?
                """,
                (usage_id,),
            ).fetchone()

            if row is None:
                raise LookupError("Generation usage not found.")

            maximum, status, charged = row[:3]
            stored_tokens = row[3:6]
            stored_outcome = row[6]
            stored_extra = row[7:10]
            stored_valid, snapshot, stored_basis = row[10:13]
            pricing = GeminiBillingSettings(**json.loads(snapshot)) if snapshot else None
            calculated = calculate_gemini_cost(pricing, usage_metadata) if pricing else None
            if pricing is not None and pricing.mode == "paid" and not cost_excluded:
                # A reported cost can exceed a badly configured reservation.
                # Record it in full; the next budget check must see the overrun.
                actual_micro_usd = calculated
            basis = (
                "not_billed" if cost_excluded else
                "token_estimate" if calculated is not None else
                "unknown" if actual_micro_usd is None else
                "free_tier" if pricing is not None and pricing.mode == "free" else "recorded"
            )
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
                    and tuple(stored_extra) == extra_tokens
                    and stored_valid == int(metadata_valid)
                    and stored_basis == basis
                ):
                    return
                raise ValueError("Generation usage is already finalized.")

            if (
                actual_micro_usd is not None
                and actual_micro_usd > maximum
                and calculated is None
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
                    total_tokens = ?, cached_input_tokens = ?, tool_input_tokens = ?,
                    usage_metadata_valid = ?, cost_basis = ?,
                    finished_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (
                    target_status,
                    actual_micro_usd,
                    *tokens,
                    generation_outcome,
                    *extra_tokens,
                    int(metadata_valid), basis,
                    usage_id,
                ),
            )

def save_generation(usage_id: int, post_id: int, drafts: list[dict], **accounting) -> list[dict]:
    """Commit captions and final usage together; never expose a partial save."""
    with connect_db() as connection:
        with connection:
            begin_immediate(connection)
            row = connection.execute("SELECT post_id FROM generation_usage WHERE id = ?", (usage_id,)).fetchone()
            if row is None or row[0] != post_id:
                raise ValueError("Generation reservation does not match the article.")
            saved = insert_variants(post_id, drafts, connection=connection)
            finish_generation(usage_id, connection=connection, generation_outcome="saved", **accounting)
            return saved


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
    recover_stale_generations(post_id)

    columns = (
        "id", "provider", "status", "created_at", "finished_at",
        "reserved_micro_usd", "charged_micro_usd",
        "input_tokens", "output_tokens", "thinking_tokens",
        "generation_outcome",
        "total_tokens", "cached_input_tokens", "tool_input_tokens",
        "usage_metadata_valid", "pricing_snapshot", "cost_basis",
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

    result = [dict(zip(columns, row)) for row in rows]
    for row in result:
        row["pricing_snapshot"] = json.loads(row["pricing_snapshot"]) if row["pricing_snapshot"] else None
    return result


def settle_generation_cost(usage_id: int) -> int:
    """Retry settlement using immutable stored prices and reported usage only."""
    with connect_db() as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            begin_immediate(connection)
            row = connection.execute("SELECT * FROM generation_usage WHERE id = ?", (usage_id,)).fetchone()
            if row is None:
                raise LookupError("Generation usage not found.")
            if row["status"] == "completed" and row["cost_basis"] == "token_estimate":
                return row["charged_micro_usd"]
            if row["status"] != "uncertain" or not row["finished_at"] or not row["pricing_snapshot"]:
                raise ValueError("This attempt cannot be settled from recorded usage.")
            pricing = GeminiBillingSettings(**json.loads(row["pricing_snapshot"]))
            usage = GeminiTokenUsage(
                row["input_tokens"], row["output_tokens"], row["thinking_tokens"],
                row["total_tokens"], row["cached_input_tokens"], row["tool_input_tokens"],
                bool(row["usage_metadata_valid"]),
            )
            cost = calculate_gemini_cost(pricing, usage)
            if cost is None:
                raise ValueError("Recorded pricing or token usage is incomplete or inconsistent.")
            connection.execute(
                "UPDATE generation_usage SET charged_micro_usd = ?, status = 'completed', "
                "cost_basis = 'token_estimate' WHERE id = ?", (cost, usage_id),
            )
            return cost
