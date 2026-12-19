import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from app import database
from auth_support import app, TEST_AUTH
from app.publishers.errors import ConfigurationError
from app.repositories.generation_usage import finish_generation, reserve_generation
from app.repositories.posts import insert_post


class GenerationUsageHTTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "usage.db"
        database.init_db()
        self.post_id = insert_post("Private source text.")
        config = patch("app.routes.posts.load_generation_budget_micro_usd", return_value=100)
        self.budget = config.start()
        self.addCleanup(config.stop)
        limit_patch = patch(
            "app.routes.posts.load_generation_max_ai_attempts",
            return_value=10,
        )
        self.attempt_limit = limit_patch.start()
        self.addCleanup(limit_patch.stop)

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def usage(self, post_id=None):
        target = self.post_id if post_id is None else post_id
        return await self.client.get(f"/posts/{target}/generation-usage")

    async def test_empty_usage_has_full_budget_and_does_not_write(self):
        response = await self.usage()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json(), {
            "post_id": self.post_id, "currency": "USD", "budget_micro_usd": 100,
            "spent_micro_usd": 0, "reserved_micro_usd": 0, "remaining_micro_usd": 100,
            "generation_count": 0, "pending_count": 0, "uncertain_count": 0,
            "ai_attempts": {
                "used": 0,
                "limit": 10,
                "remaining": 10,
            },
            "token_usage": {
                "input_tokens": None,
                "output_tokens": None,
                "thinking_tokens": None,
                "reported_generations": 0,
                "missing_generations": 0,
            },
        })
        await self.usage()
        with database.connect_db() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM generation_usage").fetchone()[0], 0)

    async def test_summary_separates_charges_from_pending_and_uncertain_reservations(self):
        completed = reserve_generation(self.post_id, "fake", 40, 100)
        finish_generation(completed, actual_micro_usd=20)
        reserve_generation(self.post_id, "fake", 30, 100)
        uncertain = reserve_generation(self.post_id, "fake", 10, 100)
        finish_generation(uncertain)
        result = (await self.usage()).json()
        self.assertEqual(result["spent_micro_usd"], 20)
        self.assertEqual(result["reserved_micro_usd"], 40)
        self.assertEqual(result["remaining_micro_usd"], 40)
        self.assertEqual(result["generation_count"], 3)
        self.assertEqual(result["pending_count"], 1)
        self.assertEqual(result["uncertain_count"], 1)

    async def test_summary_is_article_scoped_and_remaining_is_never_negative(self):
        other = insert_post("Other source.")
        reserve_generation(other, "fake", 100, 100)
        reserve_generation(self.post_id, "fake", 80, 100)
        self.budget.return_value = 50
        response = await self.usage()
        self.assertEqual(response.json()["reserved_micro_usd"], 80)
        self.assertEqual(response.json()["remaining_micro_usd"], 0)
        self.assertNotIn("Private source", response.text)

    async def test_missing_or_invalid_article_is_rejected(self):
        self.assertEqual((await self.usage(999)).status_code, 404)
        self.assertEqual((await self.usage(0)).status_code, 422)

    async def test_bad_configuration_has_safe_message(self):
        self.budget.side_effect = ConfigurationError("private-configuration-value")
        response = await self.usage()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-configuration-value", response.text)

    async def test_ai_counter_includes_all_states_and_models(self):
        completed = reserve_generation(
            self.post_id, "gemini:model-a", 0, 100
        )
        finish_generation(completed, actual_micro_usd=0)
        uncertain = reserve_generation(
            self.post_id, "gemini:model-b", 0, 100
        )
        finish_generation(uncertain)
        reserve_generation(self.post_id, "gemini:model-c", 0, 100)
        reserve_generation(self.post_id, "template", 0, 100)
        other = insert_post("Another article.")
        reserve_generation(other, "gemini:model-a", 0, 100)

        result = (await self.usage()).json()["ai_attempts"]
        self.assertEqual(result, {"used": 3, "limit": 10, "remaining": 7})

    async def test_lowered_limit_never_reports_negative_remaining(self):
        for _ in range(3):
            reserve_generation(self.post_id, "gemini:test", 0, 100)
        self.attempt_limit.return_value = 2
        result = (await self.usage()).json()["ai_attempts"]
        self.assertEqual(result, {"used": 3, "limit": 2, "remaining": 0})

    async def test_invalid_attempt_configuration_has_safe_error(self):
        self.attempt_limit.side_effect = ConfigurationError("private-config-details")
        response = await self.usage()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private-config-details", response.text)

    async def test_reported_tokens_are_summed_and_missing_are_counted(self):
        for tokens in ((120, 80, 30), (100, 50, 0)):
            usage_id = reserve_generation(
                self.post_id, "gemini:test", 0, 100
            )
            finish_generation(
                usage_id,
                actual_micro_usd=0,
                token_usage=tokens,
            )

        reserve_generation(self.post_id, "gemini:test", 0, 100)
        result = (await self.usage()).json()["token_usage"]
        self.assertEqual(result, {
            "input_tokens": 220,
            "output_tokens": 130,
            "thinking_tokens": 30,
            "reported_generations": 2,
            "missing_generations": 1,
        })

    async def test_template_usage_does_not_count_as_missing_gemini_metadata(self):
        usage_id = reserve_generation(
            self.post_id, "template", 0, 100
        )
        finish_generation(usage_id, actual_micro_usd=0)
        result = (await self.usage()).json()["token_usage"]
        self.assertIsNone(result["input_tokens"])
        self.assertEqual(result["reported_generations"], 0)
        self.assertEqual(result["missing_generations"], 0)

    async def test_zero_tokens_are_known_and_other_articles_are_excluded(self):
        usage_id = reserve_generation(
            self.post_id, "gemini:test", 0, 100
        )
        finish_generation(
            usage_id,
            actual_micro_usd=0,
            token_usage=(0, 0, 0),
        )
        other = insert_post("Another article.")
        other_usage = reserve_generation(
            other, "gemini:test", 0, 100
        )
        finish_generation(
            other_usage,
            actual_micro_usd=0,
            token_usage=(999, 999, 999),
        )
        result = (await self.usage()).json()["token_usage"]
        self.assertEqual(result, {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "reported_generations": 1,
            "missing_generations": 0,
        })
