import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app import database
from auth_support import app, TEST_AUTH
from app.repositories.posts import insert_post
from app.repositories.variants import find_variant, insert_variants


class ReviewGroundingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "grounding.db"
        database.init_db()
        self.post_id = insert_post(
            "We interviewed 25 teams. Adoption grew by 40 percent."
        )
        self.variant = insert_variants(self.post_id, [{
            "platform": "mock_linkedin",
            "text": "Practical lessons from our interviews.",
        }])[0]

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    def set_stored_variant(self, text, status="draft"):
        # Simulate existing records that predate edit/approval grounding.
        with database.connect_db() as connection:
            with connection:
                connection.execute(
                    "UPDATE variants SET text = ?, status = ? WHERE id = ?",
                    (text, status, self.variant["id"]),
                )

    async def edit(self, text):
        return await self.client.patch(
            f"/variants/{self.variant['id']}", json={"text": text},
        )

    async def review(self, decision="approve"):
        return await self.client.post(
            f"/variants/{self.variant['id']}/{decision}",
        )

    async def test_invalid_edit_preserves_existing_text_and_review_status(self):
        for status in ("draft", "approved", "rejected"):
            for text in (
                "Trusted by 500 teams.",
                "Adoption grew by 25%.",
                "Change: -25 teams.",
            ):
                with self.subTest(status=status, text=text):
                    self.set_stored_variant("Original reviewed caption.", status)
                    before = find_variant(self.variant["id"])
                    response = await self.edit(text)
                    self.assertEqual(response.status_code, 422)
                    self.assertIn("absent from the source", response.text)
                    self.assertEqual(find_variant(self.variant["id"]), before)

    async def test_approval_rechecks_unsupported_legacy_numbers(self):
        for text in ("Trusted by 500 teams.", "Adoption grew by 25%."):
            with self.subTest(text=text):
                self.set_stored_variant(text)
                before = find_variant(self.variant["id"])
                response = await self.review()
                self.assertEqual(response.status_code, 409)
                self.assertIn("absent from the source", response.text)
                self.assertEqual(find_variant(self.variant["id"]), before)

    async def test_supported_numeric_edit_requires_fresh_approval(self):
        self.set_stored_variant("Previously approved caption.", "approved")
        text = "We interviewed 25 teams. Adoption grew by 40%."
        edited = await self.edit(text)
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["status"], "draft")
        self.assertEqual(edited.json()["text"], text)
        approved = await self.review()
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(find_variant(self.variant["id"])["status"], "approved")

    async def test_ungrounded_draft_can_still_be_rejected(self):
        self.set_stored_variant("Trusted by 500 teams.")
        response = await self.review("reject")
        self.assertEqual(response.status_code, 200)
        stored = find_variant(self.variant["id"])
        self.assertEqual(stored["status"], "rejected")
        self.assertEqual(stored["text"], "Trusted by 500 teams.")

    async def test_other_articles_cannot_supply_numeric_evidence(self):
        insert_post("Trusted by 500 teams.")
        response = await self.edit("Trusted by 500 teams.")
        self.assertEqual(response.status_code, 422)
        self.set_stored_variant("Trusted by 500 teams.")
        response = await self.review()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(find_variant(self.variant["id"])["status"], "draft")

    async def test_removing_unsupported_numbers_allows_approval(self):
        self.set_stored_variant("Trusted by 500 teams.", "rejected")
        response = await self.edit("Practical lessons from our interviews.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "draft")
        response = await self.review()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "approved")
