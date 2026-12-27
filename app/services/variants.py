from app.profiles import validate_variant
from app.repositories.variants import find_variant, insert_variants, list_variants, update_variant_text
from app.generator import generate_variants
from app.generators.grounding import validate_numeric_grounding
from app.generators.caption_safety import validate_caption_safety
from app.config import load_generation_budget_micro_usd, load_generation_max_ai_attempts
from app.config import load_gemini_billing_settings
from app.repositories.generation_usage import reserve_generation, finish_generation
from app.services.posts import require_post
from app.generators.registry import get_caption_generator
from app.generators.gemini import GeminiCaptionGenerator, GeminiGenerationError
from app.publishers.errors import ConfigurationError

def edit_variant(variant_id: int, text: str) -> dict:
    variant = find_variant(variant_id)

    if variant is None:
        raise LookupError("Variant not found.")

    if variant["status"] not in {"draft", "approved", "rejected"}:
        raise RuntimeError("This variant cannot be edited.")

    errors = validate_variant(variant["platform"], text)
    post = require_post(variant["post_id"])
    errors.extend(validate_numeric_grounding(post["markdown"], text))
    errors.extend(validate_caption_safety(
        post["markdown"], text, source_url=post.get("source_url"),
    ))
    if errors:
        raise ValueError(" ".join(errors))

    if not update_variant_text(variant, text):
        raise RuntimeError("Variant changed or has a scheduled job. Reload before editing.")

    return {**variant, "text": text, "status": "draft"}

class VariantGenerationError(ValueError):
    def __init__(self, platform: str, errors: list[str]):
        self.detail = {"platform": platform, "errors": errors}
        super().__init__(" ".join(errors))

def _generation_tokens(provider) -> tuple[int | None, int | None, int | None] | None:
    if not isinstance(provider, GeminiCaptionGenerator):
        return None

    usage = provider.last_usage
    if usage is None:
        return None

    return (
        usage.input_tokens,
        usage.output_tokens,
        usage.thinking_tokens,
    )

def create_post_variants(post_id: int) -> list[dict]:
    post = require_post(post_id)
    provider_name, provider = get_caption_generator()

    reservation = 0
    known_cost = 0
    billing = None

    if isinstance(provider, GeminiCaptionGenerator):
        billing = load_gemini_billing_settings()
        if billing.pricing_model is not None and billing.pricing_model != provider.model:
            raise ConfigurationError("Gemini pricing does not match the request model.")
        reservation = billing.request_reservation_micro_usd
        known_cost = 0 if billing.mode == "free" else None

    usage_id = reserve_generation(
        post_id,
        provider_name,
        reservation,
        load_generation_budget_micro_usd(),
        max_ai_attempts=load_generation_max_ai_attempts(),
        billing_settings=billing,
    )

    try:
        drafts = generate_variants(
            post["markdown"],
            generator=provider,
        )
    except GeminiGenerationError as error:
        finish_generation(
            usage_id,
            actual_micro_usd=None if error.uncertain else known_cost,
            token_usage=_generation_tokens(provider),
            usage_metadata=provider.last_usage if isinstance(provider, GeminiCaptionGenerator) else None,
            generation_outcome=error.generation_outcome,
        )
        raise
    except Exception:
        finish_generation(
            usage_id,
            token_usage=_generation_tokens(provider),
            usage_metadata=provider.last_usage if isinstance(provider, GeminiCaptionGenerator) else None,
            generation_outcome="failed",
        )
        raise

    for draft in drafts:
        errors = validate_variant(
            draft["platform"],
            draft["text"],
        )
        errors.extend(
            validate_numeric_grounding(
                post["markdown"],
                draft["text"],
            )
        )
        errors.extend(validate_caption_safety(
            post["markdown"], draft["text"], source_url=post.get("source_url"),
        ))

        if errors:
            finish_generation(
                usage_id,
                actual_micro_usd=known_cost,
                token_usage=_generation_tokens(provider),
                usage_metadata=provider.last_usage if isinstance(provider, GeminiCaptionGenerator) else None,
                generation_outcome="rejected",
            )
            raise VariantGenerationError(
                draft["platform"],
                errors,
            )

    try:
        saved = insert_variants(post_id, drafts)
    except Exception:
        finish_generation(
            usage_id,
            actual_micro_usd=known_cost,
            token_usage=_generation_tokens(provider),
            usage_metadata=provider.last_usage if isinstance(provider, GeminiCaptionGenerator) else None,
            generation_outcome="failed",
        )
        raise
    finish_generation(
        usage_id,
        actual_micro_usd=known_cost,
        token_usage=_generation_tokens(provider),
        usage_metadata=provider.last_usage if isinstance(provider, GeminiCaptionGenerator) else None,
        generation_outcome="saved",
    )
    return saved


def get_post_variants(post_id: int) -> list[dict]:
    require_post(post_id)
    return list_variants(post_id)
