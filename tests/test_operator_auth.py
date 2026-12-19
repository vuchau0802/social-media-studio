import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from app import database
from app.config import OperatorSettings, load_operator_settings
from app.main import create_app
from app.publishers.errors import ConfigurationError

AUTH = ("test-operator", "dummy-operator-password-for-security-tests")


class OperatorAuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, database, "DB_PATH", database.DB_PATH)
        database.DB_PATH = Path(directory.name) / "auth.db"
        database.init_db()
        self.app = create_app(operator_settings=OperatorSettings(*AUTH))

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_anonymous_access_is_denied_across_all_application_surfaces(self):
        for method, path in (
            ("GET", "/dashboard"), ("GET", "/static/dashboard.js"),
            ("GET", "/docs"), ("GET", "/openapi.json"),
            ("GET", "/posts"), ("POST", "/posts"),
            ("POST", "/posts/1/variants"), ("POST", "/variants/1/approve"),
            ("POST", "/variants/1/schedule"), ("POST", "/publish-jobs/1/reconcile"),
            ("GET", "/accounts"), ("POST", "/accounts/1/disconnect"),
            ("GET", "/publish-history"), ("GET", "/publish-summary"),
            ("POST", "/oauth/mastodon/start"),
            ("GET", "/oauth/mastodon/callback?state=dummy-state&code=dummy-code"),
        ):
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path)
                self.assertEqual(response.status_code, 401)
                self.assertIn("Basic", response.headers["www-authenticate"])
                self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_authenticated_operator_can_load_dashboard_assets_and_api(self):
        for path in ("/dashboard", "/static/dashboard.js", "/static/dashboard.css", "/docs", "/openapi.json", "/posts"):
            with self.subTest(path=path):
                response = await self.client.get(path, auth=AUTH)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_incorrect_username_or_password_is_rejected(self):
        for auth in (("other-user", AUTH[1]), (AUTH[0], "wrong-password")):
            response = await self.client.get("/accounts", auth=auth)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(auth[1], response.text)

    async def test_malformed_authorization_is_rejected(self):
        for value in ("Basic !!!", "Bearer dummy-token", "Basic /w==", "Basic bm9jb2xvbg=="):
            with self.subTest(value=value):
                response = await self.client.get("/posts", headers={"Authorization": value})
                self.assertEqual(response.status_code, 401)

    async def test_duplicate_authorization_headers_are_rejected(self):
        authorization = httpx.BasicAuth(*AUTH).auth_flow(httpx.Request("GET", "http://testserver"))
        header = next(authorization).headers["authorization"]
        response = await self.client.get("/posts", headers=[("Authorization", header), ("Authorization", header)])
        self.assertEqual(response.status_code, 401)

    async def test_only_read_only_health_checks_are_public(self):
        for path in ("/health", "/ready", "/worker-health"):
            response = await self.client.get(path)
            self.assertIn(response.status_code, (200, 503))
            self.assertNotIn("www-authenticate", response.headers)
        self.assertEqual((await self.client.post("/health")).status_code, 401)

    async def test_missing_configuration_fails_closed_without_secret_details(self):
        app = create_app()
        with patch("app.security.operator_auth.load_operator_settings", side_effect=ConfigurationError("private-settings-value")):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.get("/posts", auth=AUTH)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("private-settings-value", response.text)
                self.assertEqual((await client.get("/health")).status_code, 200)

    async def test_cross_origin_writes_are_blocked_even_with_credentials(self):
        for headers in (
            {"Origin": "https://other.example"}, {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
        ):
            response = await self.client.post("/posts", json={"markdown": "Sample."}, auth=AUTH, headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual((await self.client.get("/posts", auth=AUTH)).json(), [])

    async def test_same_origin_and_authenticated_command_line_writes_work(self):
        for headers in ({"Origin": "http://testserver"}, {}):
            response = await self.client.post("/posts", json={"markdown": "Sample."}, auth=AUTH, headers=headers)
            self.assertEqual(response.status_code, 201)
        self.assertEqual(len((await self.client.get("/posts", auth=AUTH)).json()), 2)

    async def test_anonymous_mutation_never_reaches_business_logic(self):
        with patch("app.routes.posts.create_stored_post") as save:
            response = await self.client.post("/posts", json={"markdown": "Sample."})
        self.assertEqual(response.status_code, 401)
        save.assert_not_called()

    async def test_authentication_failures_keep_request_ids_and_hide_credentials_in_logs(self):
        with self.assertLogs("studio.requests", level="INFO") as captured:
            response = await self.client.get("/posts", auth=(AUTH[0], "private-wrong-password"))
            await self.client.get("/dashboard", auth=AUTH)
        self.assertTrue(response.headers.get("X-Request-ID"))
        logs = " ".join(captured.output)
        self.assertNotIn("private-wrong-password", logs)
        self.assertNotIn(AUTH[1], logs)
        self.assertIn('"status": 401', logs)

    async def test_changed_credentials_invalidate_previous_password(self):
        app = create_app()
        changed = OperatorSettings(AUTH[0], "a-different-dummy-password-for-tests")
        with patch("app.security.operator_auth.load_operator_settings", return_value=changed):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                self.assertEqual((await client.get("/posts", auth=AUTH)).status_code, 401)
                self.assertEqual((await client.get("/posts", auth=(changed.username, changed.password))).status_code, 200)


class OperatorConfigTests(unittest.TestCase):
    def test_missing_credentials_are_rejected(self):
        with patch("app.config.dotenv_values", return_value={}):
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigurationError):
                    load_operator_settings()

    def test_environment_overrides_file_and_password_is_hidden_from_repr(self):
        with patch("app.config.dotenv_values", return_value={"STUDIO_OPERATOR_USERNAME": "file-user", "STUDIO_OPERATOR_PASSWORD": "a-long-dummy-file-password"}):
            with patch.dict(os.environ, {"STUDIO_OPERATOR_USERNAME": AUTH[0], "STUDIO_OPERATOR_PASSWORD": AUTH[1]}, clear=True):
                settings = load_operator_settings()
        self.assertEqual(settings.username, AUTH[0])
        self.assertEqual(settings.password, AUTH[1])
        self.assertNotIn(AUTH[1], repr(settings))

    def test_weak_passwords_and_invalid_usernames_are_rejected(self):
        for username, password in (("admin", "short"), ("admin", "x" * 11), ("", AUTH[1]), ("user:name", AUTH[1]), ("admin", "x" * 257), ("admin", AUTH[1] + "\n")):
            with self.subTest(username=username):
                with self.assertRaises(ConfigurationError):
                    OperatorSettings(username, password)

    def test_password_length_boundaries_are_accepted(self):
        for length in (12, 256):
            with self.subTest(length=length):
                settings = OperatorSettings("admin", "x" * length)
                self.assertEqual(len(settings.password), length)
