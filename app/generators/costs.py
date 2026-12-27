"""Text-only standard-request estimates, rounded up once per request."""

from app.config import GeminiBillingSettings
from app.generators.gemini import GeminiTokenUsage


def calculate_gemini_cost(
    pricing: GeminiBillingSettings, usage: GeminiTokenUsage | None,
) -> int | None:
    if pricing.mode != "paid" or not pricing.pricing_model or usage is None:
        return None
    rates = (
        pricing.input_rate_micro_usd_per_million,
        pricing.cached_input_rate_micro_usd_per_million,
        pricing.output_rate_micro_usd_per_million,
    )
    if any(type(rate) is not int or not 0 <= rate <= 999_999_999_999 for rate in rates):
        return None
    counts = (
        usage.input_tokens, usage.output_tokens, usage.thinking_tokens,
        usage.total_tokens, usage.cached_input_tokens, usage.tool_input_tokens,
    )
    if not usage.metadata_valid or any(
        value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000)
        for value in counts
    ):
        return None
    prompt, output, thinking, total, cached, tools = counts
    if prompt is None or output is None or tools not in (None, 0):
        return None
    # This generator sends text only and does not enable tools. A complete
    # total can account for omitted thinking, without inventing a stored zero.
    if thinking is None:
        if total is None or total < prompt + output:
            return None
        thinking = total - prompt - output
    if total is not None and total != prompt + output + thinking:
        return None
    input_rate, cached_rate, output_rate = rates
    if cached is None:
        # Unknown caching cannot affect the price only when both rates agree.
        if input_rate != cached_rate:
            return None
        cached = 0
    if cached > prompt:
        return None
    numerator = (
        (prompt - cached) * input_rate + cached * cached_rate
        + (output + thinking) * output_rate
    )
    return (numerator + 999_999) // 1_000_000
