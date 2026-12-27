"""One real-browser workflow against a temporary, mock-only application."""

import os
import socket
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import uvicorn
from playwright.sync_api import expect, sync_playwright


class DashboardWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database_path = Path(directory.name) / "browser-workflow.db"
        env = patch.dict(os.environ, {
            "STUDIO_DB_PATH": str(database_path),
            "STUDIO_OPERATOR_USERNAME": "browser-operator",
            "STUDIO_OPERATOR_PASSWORD": "dummy-browser-workflow-password",
            "CAPTION_GENERATOR": "template",
            "GENERATION_BUDGET_MICRO_USD": "0",
            "GENERATION_MAX_AI_ATTEMPTS_PER_ARTICLE": "10",
            "PUBLISHER_MOCK_X": "mock_x",
            "PUBLISHER_MOCK_LINKEDIN": "mock_linkedin",
            "PUBLISHER_MASTODON": "mock_x",
            "GEMINI_API_KEY": "",
            "MASTODON_BASE_URL": "",
            "MASTODON_ACCESS_TOKEN": "",
            "MASTODON_CLIENT_ID": "",
            "MASTODON_CLIENT_SECRET": "",
            "STUDIO_TOKEN_ENCRYPTION_KEY": "",
        })
        env.start()
        self.addCleanup(env.stop)

        # Import after setting the temporary path, and never load the real .env.
        from app import database
        from app.config import OperatorSettings
        from app.main import create_app

        self.database = database
        for replacement in (
            patch.object(database, "DB_PATH", database_path),
            patch("app.config.ENV_PATH", Path(directory.name) / "unused.env"),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        self.base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"

        original_send = httpx.Client.send

        def local_only(client, request, *args, **kwargs):
            url = urlsplit(str(request.url))
            if f"{url.scheme}://{url.netloc}" != self.base_url:
                raise AssertionError("Browser workflow attempted an external HTTP request.")
            return original_send(client, request, *args, **kwargs)

        guard = patch("httpx.Client.send", new=local_only)
        guard.start()
        self.addCleanup(guard.stop)

        application = create_app(operator_settings=OperatorSettings(
            "browser-operator", "dummy-browser-workflow-password",
        ))
        self.server = uvicorn.Server(uvicorn.Config(
            application, host="127.0.0.1", port=0,
            access_log=False, proxy_headers=False, log_level="warning",
        ))
        self.thread = Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.addCleanup(self.stop_server)
        self.thread.start()
        with httpx.Client(trust_env=False, timeout=0.5) as client:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    if client.get(self.base_url + "/ready").status_code == 200:
                        break
                except httpx.RequestError:
                    pass
                if not self.thread.is_alive():
                    self.fail("Isolated browser-test server exited during startup.")
                time.sleep(0.05)
            else:
                self.fail("Isolated browser-test server did not become ready.")

    def stop_server(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        self.assertFalse(self.thread.is_alive(), "Browser-test server did not stop.")

    def test_create_edit_approve_schedule_and_view_mock_publication(self):
        edited = "Our team reviews captions before scheduling. #Publishing"
        errors = []
        external_requests = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    http_credentials={
                        "username": "browser-operator", "password": "dummy-browser-workflow-password",
                        "origin": self.base_url,
                    },
                    timezone_id="UTC", service_workers="block",
                )

                def local_route(route):
                    url = urlsplit(route.request.url)
                    if f"{url.scheme}://{url.netloc}" == self.base_url:
                        route.continue_()
                    else:
                        external_requests.append(route.request.url)
                        route.abort()

                context.route("**/*", local_route)
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(self.base_url + "/dashboard")
                expect(page.get_by_role("heading", name="Campaign workspace")).to_be_visible()
                expect(page.locator("#database-status")).to_have_text("Ready")

                page.get_by_label("Markdown", exact=True).fill(
                    "# Browser workflow\n\nOur team reviews platform captions before scheduling. "
                    "Approved content is saved for reliable publication."
                )
                page.get_by_role("button", name="Save article", exact=True).click()
                expect(page.locator("#save-message")).to_have_text("Article #1 saved.")
                page.locator("#articles").get_by_role("button", name="Open article").click()
                expect(page.locator("#generate-drafts")).to_be_enabled()
                pending_usage = []

                def hold_usage(route):
                    pending_usage.append(route)
                    page.evaluate("window.generationUsagePending = true")

                page.route("**/posts/1/generation-usage", hold_usage)
                page.locator("#generate-drafts").click()
                page.wait_for_function("window.generationUsagePending === true")
                # Review controls must not appear while generation is still busy.
                expect(page.locator("#drafts > article")).to_have_count(0)
                expect(page.locator("#generate-drafts")).to_be_disabled()
                pending_usage[0].continue_()
                page.unroute("**/posts/1/generation-usage", hold_usage)
                expect(page.locator("#drafts > article")).to_have_count(3)

                card = page.locator("#drafts > article").first
                card.get_by_role("button", name="Approve", exact=True).click()
                expect(card.get_by_role("heading")).to_have_text("mock_x · approved")
                card.get_by_label("Caption", exact=True).fill(edited)
                card.get_by_role("button", name="Save changes", exact=True).click()
                expect(card.get_by_role("heading")).to_have_text("mock_x · draft")
                expect(card.get_by_role("button", name="Schedule", exact=True)).to_have_count(0)
                card.get_by_role("button", name="Approve", exact=True).click()
                expect(card.get_by_role("heading")).to_have_text("mock_x · approved")

                future = datetime.now(timezone.utc) + timedelta(minutes=2)
                card.get_by_label("Publish date and time").fill(future.strftime("%Y-%m-%dT%H:%M"))
                card.get_by_role("button", name="Schedule", exact=True).click()
                expect(page.locator("#jobs").get_by_role("heading")).to_have_text("Job #1 · pending")

                with self.database.connect_db() as connection:
                    job = connection.execute(
                        "SELECT jobs.id, jobs.text, jobs.scheduled_at, jobs.idempotency_key, "
                        "publishers.adapter, jobs.account_id FROM publish_jobs AS jobs "
                        "JOIN job_publishers AS publishers ON publishers.job_id = jobs.id"
                    ).fetchone()
                    self.assertEqual(job[1], edited)
                    self.assertGreater(datetime.fromisoformat(job[2]), datetime.now(timezone.utc))
                    self.assertEqual(job[4:], ("mock_x", None))
                    # Advance only this fixture's job, avoiding a wall-clock wait.
                    with connection:
                        connection.execute(
                            "UPDATE publish_jobs SET scheduled_at = ? WHERE id = ?",
                            ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), job[0]),
                        )
                from app.worker import run_once
                self.assertTrue(run_once())

                page.get_by_role("button", name="Refresh", exact=True).click()
                expect(page.locator("#jobs").get_by_role("heading")).to_have_text("Job #1 · published")
                expect(page.locator("#history").get_by_role("heading")).to_have_text("Job #1 · success")
                link = page.locator("#history").get_by_role("link", name="View publication")
                publication_url = link.get_attribute("href")
                self.assertTrue(publication_url.startswith(self.base_url + "/mock-publications/"))
                with page.expect_popup() as popup_info:
                    link.click()
                popup_info.value.wait_for_url(publication_url)
                publication = context.request.get(publication_url)
                self.assertEqual(publication.status, 200)
                result = publication.json()
                self.assertEqual((result["platform"], result["text"], result["idempotency_key"]), ("mock_x", edited, job[3]))
                self.assertEqual(errors, [])
                self.assertEqual(external_requests, [])
            finally:
                browser.close()
