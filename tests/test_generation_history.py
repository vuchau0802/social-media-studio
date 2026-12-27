import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app import database
from auth_support import app, TEST_AUTH
from app.repositories.generation_usage import (
    finish_generation,
    reserve_generation,
)
from app.repositories.posts import insert_post


class GenerationHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)

        database.DB_PATH = Path(directory.name) / "history.db"
        database.init_db()
        self.post_id = insert_post("Private article text.")

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def history(self, query=""):
        return await self.client.get(
            f"/posts/{self.post_id}/generation-history{query}"
        )

    async def test_empty_history_is_read_only(self):
        response = await self.history()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])
        self.assertEqual(
            response.headers["cache-control"],
            "no-store",
        )

    async def test_history_returns_public_attempt_metadata(self):
        usage_id = reserve_generation(
            self.post_id, "gemini:test-model", 0, 0
        )
        finish_generation(
            usage_id,
            actual_micro_usd=0,
            token_usage=(120, 80, 0),
        )

        response = await self.history()
        row = response.json()[0]

        self.assertEqual(set(row), {
            "id", "provider", "status",
            "created_at", "finished_at",
            "reserved_micro_usd", "charged_micro_usd",
            "input_tokens", "output_tokens", "thinking_tokens",
            "generation_outcome",
            "total_tokens", "cached_input_tokens", "tool_input_tokens",
            "usage_metadata_valid", "pricing_snapshot", "cost_basis",
        })
        self.assertEqual(row["provider"], "gemini:test-model")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["input_tokens"], 120)
        self.assertNotIn("Private article text", response.text)

    async def test_history_is_paginated_and_article_scoped(self):
        ids = [
            reserve_generation(self.post_id, "template", 0, 0)
            for _ in range(3)
        ]

        other = insert_post("Another article.")
        reserve_generation(other, "template", 0, 0)

        response = await self.history("?limit=1&offset=1")

        self.assertEqual(
            [row["id"] for row in response.json()],
            [ids[1]],
        )

    async def test_missing_article_and_invalid_pagination(self):
        response = await self.client.get(
            "/posts/999/generation-history"
        )
        self.assertEqual(response.status_code, 404)

        for query in (
            "?limit=0",
            "?limit=101",
            "?offset=-1",
        ):
            with self.subTest(query=query):
                response = await self.history(query)
                self.assertEqual(response.status_code, 422)
