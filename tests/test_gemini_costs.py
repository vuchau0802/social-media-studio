import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import database
from app.config import GeminiBillingSettings, load_gemini_billing_settings
from app.generators.costs import calculate_gemini_cost
from app.generators.gemini import GeminiTokenUsage, parse_token_usage
from app.publishers.errors import ConfigurationError
from app.repositories.generation_usage import (
    GenerationBudgetExceeded, finish_generation, generation_summary,
    list_generation_usage, reserve_generation, settle_generation_cost,
)
from app.repositories.posts import insert_post


# Deliberately synthetic test rates, not a published Gemini price list.
PRICING = GeminiBillingSettings("paid", 200, "test-model", 1_000_000, 200_000, 2_000_000)
USAGE = GeminiTokenUsage(100, 20, 5, 125, 25, 0)


class GeminiCostCalculationTests(unittest.TestCase):
    def test_cached_input_is_not_double_counted_and_thinking_is_billed(self):
        # 75 uncached + 5 cached + 50 output/thinking micro-USD.
        self.assertEqual(calculate_gemini_cost(PRICING, USAGE), 130)

    def test_rounds_up_once_after_summing_components(self):
        rates = replace(PRICING, input_rate_micro_usd_per_million=1,
                        cached_input_rate_micro_usd_per_million=1,
                        output_rate_micro_usd_per_million=1)
        self.assertEqual(calculate_gemini_cost(rates, GeminiTokenUsage(1, 1, 1, 3, 0)), 1)

    def test_explicit_zero_usage_can_settle_to_zero(self):
        self.assertEqual(calculate_gemini_cost(PRICING, GeminiTokenUsage(0, 0, 0, 0, 0)), 0)

    def test_total_can_account_for_omitted_thinking_without_mutating_report(self):
        usage = replace(USAGE, thinking_tokens=None)
        self.assertEqual(calculate_gemini_cost(PRICING, usage), 130)
        self.assertIsNone(usage.thinking_tokens)

    def test_incomplete_reports_do_not_release_reservations(self):
        for usage in (
            None, replace(USAGE, input_tokens=None), replace(USAGE, output_tokens=None),
            replace(USAGE, cached_input_tokens=None),
            replace(USAGE, thinking_tokens=None, total_tokens=None),
        ):
            with self.subTest(usage=usage):
                self.assertIsNone(calculate_gemini_cost(PRICING, usage))

    def test_inconsistent_totals_and_cache_counts_are_not_priced(self):
        for usage in (
            replace(USAGE, total_tokens=124), replace(USAGE, cached_input_tokens=101),
            replace(USAGE, thinking_tokens=None, total_tokens=119),
            replace(USAGE, input_tokens=-1), replace(USAGE, output_tokens=True),
        ):
            with self.subTest(usage=usage):
                self.assertIsNone(calculate_gemini_cost(PRICING, usage))

    def test_missing_cache_count_is_usable_only_when_price_is_cache_independent(self):
        pricing = replace(PRICING, cached_input_rate_micro_usd_per_million=1_000_000)
        self.assertEqual(calculate_gemini_cost(pricing, replace(USAGE, cached_input_tokens=None)), 150)

    def test_invalid_metadata_and_unsupported_tool_usage_hold_cost_unknown(self):
        self.assertIsNone(calculate_gemini_cost(PRICING, replace(USAGE, metadata_valid=False)))
        self.assertIsNone(calculate_gemini_cost(PRICING, replace(USAGE, tool_input_tokens=1)))
        usage = parse_token_usage({"usageMetadata": {
            "promptTokenCount": 100, "candidatesTokenCount": 20,
            "thoughtsTokenCount": -1, "totalTokenCount": 125, "cachedContentTokenCount": 25,
        }})
        self.assertEqual(usage.input_tokens, 100)
        self.assertFalse(usage.metadata_valid)
        self.assertIsNone(calculate_gemini_cost(PRICING, usage))

    def test_large_values_use_integer_arithmetic(self):
        rate = 999_999_999_999
        pricing = replace(PRICING, input_rate_micro_usd_per_million=rate,
                          cached_input_rate_micro_usd_per_million=rate,
                          output_rate_micro_usd_per_million=rate)
        self.assertEqual(calculate_gemini_cost(
            pricing, GeminiTokenUsage(333_333_333, 333_333_333, 333_333_333, 999_999_999, 0)
        ), (999_999_999 * rate + 999_999) // 1_000_000)

    def test_unpriced_or_free_settings_do_not_claim_paid_token_cost(self):
        for pricing in (GeminiBillingSettings("paid", 200), GeminiBillingSettings("free", 0)):
            self.assertIsNone(calculate_gemini_cost(pricing, USAGE))


class GeminiPricingConfigTests(unittest.TestCase):
    def values(self):
        return {
            "GEMINI_BILLING_MODE": "paid", "GEMINI_REQUEST_RESERVATION_MICRO_USD": "200",
            "GEMINI_MODEL": "test-model", "GEMINI_PRICING_MODEL": "test-model",
            "GEMINI_INPUT_RATE_MICRO_USD_PER_MILLION": "1000000",
            "GEMINI_CACHED_INPUT_RATE_MICRO_USD_PER_MILLION": "200000",
            "GEMINI_OUTPUT_RATE_MICRO_USD_PER_MILLION": "2000000",
        }

    def load(self, values, env=None):
        with patch("app.config.dotenv_values", return_value=values), patch.dict(os.environ, env or {}, clear=True):
            return load_gemini_billing_settings()

    def test_paid_rates_bind_to_the_configured_model(self):
        self.assertEqual(self.load(self.values()), PRICING)
        for value in ("", "different-model"):
            with self.assertRaises(ConfigurationError):
                self.load({**self.values(), "GEMINI_PRICING_MODEL": value})

    def test_paid_rates_must_be_explicit_valid_integers(self):
        for key in self.values():
            if "_RATE_" not in key:
                continue
            for value in ("", "-1", "1.5", "NaN", "1000000000000"):
                with self.subTest(key=key, value=value), self.assertRaises(ConfigurationError):
                    self.load({**self.values(), key: value})

    def test_free_mode_needs_no_rates(self):
        self.assertEqual(self.load({
            "GEMINI_BILLING_MODE": "free", "GEMINI_REQUEST_RESERVATION_MICRO_USD": "0",
        }), GeminiBillingSettings("free", 0))

    def test_environment_price_overrides_file(self):
        self.assertEqual(
            self.load(self.values(), {"GEMINI_OUTPUT_RATE_MICRO_USD_PER_MILLION": "3000000"}),
            replace(PRICING, output_rate_micro_usd_per_million=3_000_000),
        )


class GeminiSettlementTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "costs.db"
        database.init_db()
        self.post_id = insert_post("Reliable publishing.")

    def reserve(self, pricing=PRICING, budget=200):
        return reserve_generation(
            self.post_id, "gemini:test-model", pricing.request_reservation_micro_usd,
            budget, billing_settings=pricing,
        )

    def test_known_cost_releases_unused_reservation_and_exposes_snapshot(self):
        usage_id = self.reserve()
        finish_generation(usage_id, usage_metadata=USAGE, generation_outcome="saved")
        row = list_generation_usage(self.post_id)[0]
        self.assertEqual((row["charged_micro_usd"], row["cost_basis"], row["status"]), (130, "token_estimate", "completed"))
        self.assertEqual(row["pricing_snapshot"]["pricing_model"], "test-model")
        summary = generation_summary(self.post_id, 200)
        self.assertEqual((summary["spent_micro_usd"], summary["reserved_micro_usd"], summary["remaining_micro_usd"]), (130, 0, 70))

    def test_concurrent_settlement_is_idempotent_and_preserves_generation_outcome(self):
        usage_id = self.reserve()
        finish_generation(usage_id, usage_metadata=USAGE, generation_outcome="rejected")
        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(lambda _: settle_generation_cost(usage_id), range(8))), [130] * 8)
        finish_generation(usage_id, usage_metadata=USAGE, generation_outcome="rejected")
        self.assertEqual(list_generation_usage(self.post_id)[0]["generation_outcome"], "rejected")

    def test_overrun_is_recorded_in_full_and_blocks_further_requests(self):
        usage_id = self.reserve(replace(PRICING, request_reservation_micro_usd=50), 50)
        finish_generation(usage_id, usage_metadata=USAGE, generation_outcome="saved")
        self.assertEqual(generation_summary(self.post_id, 50)["spent_micro_usd"], 130)
        with self.assertRaises(GenerationBudgetExceeded):
            self.reserve(replace(PRICING, request_reservation_micro_usd=50), 50)

    def test_incomplete_usage_remains_reserved_after_restart(self):
        usage_id = self.reserve()
        finish_generation(usage_id, usage_metadata=replace(USAGE, cached_input_tokens=None), generation_outcome="saved")
        database.init_db()
        self.assertEqual(generation_summary(self.post_id, 200)["reserved_micro_usd"], 200)
        with self.assertRaises(ValueError):
            settle_generation_cost(usage_id)

    def test_price_changes_cannot_reprice_completed_attempt(self):
        usage_id = self.reserve()
        finish_generation(usage_id, usage_metadata=USAGE)
        with patch.dict(os.environ, {"GEMINI_OUTPUT_RATE_MICRO_USD_PER_MILLION": "9000000"}):
            self.assertEqual(settle_generation_cost(usage_id), 130)
        with self.assertRaises(ValueError):
            finish_generation(usage_id, usage_metadata=replace(USAGE, output_tokens=21, total_tokens=126))

    def test_legacy_unpriced_records_cannot_be_settled_with_current_prices(self):
        usage_id = reserve_generation(self.post_id, "gemini:test-model", 200, 200)
        finish_generation(usage_id, token_usage=(100, 20, 5))
        database.init_db()
        with self.assertRaises(ValueError):
            settle_generation_cost(usage_id)
        self.assertEqual(list_generation_usage(self.post_id)[0]["cost_basis"], "unknown")

    def test_stored_complete_report_can_be_settled_without_changing_outcome(self):
        usage_id = self.reserve()
        finish_generation(usage_id, usage_metadata=USAGE, generation_outcome="truncated")
        # Simulate a stored report awaiting accounting reconciliation.
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "UPDATE generation_usage SET charged_micro_usd = NULL, status = 'uncertain', "
                    "cost_basis = 'unknown' WHERE id = ?", (usage_id,),
                )
        self.assertEqual(settle_generation_cost(usage_id), 130)
        self.assertEqual(list_generation_usage(self.post_id)[0]["generation_outcome"], "truncated")

    def test_mismatched_model_snapshot_is_rejected_before_reservation(self):
        with self.assertRaises(ValueError):
            self.reserve(replace(PRICING, pricing_model="another-model"))
        self.assertEqual(list_generation_usage(self.post_id), [])
