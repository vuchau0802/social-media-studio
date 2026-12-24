import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import httpx

from app.config import OperatorSettings
from app.main import create_app
from app.publishers.errors import ConfigurationError
from app.security.auth_throttle import AuthFailureThrottle


AUTH = ("test-operator", "dummy-auth-throttling-password")


class AuthThrottleTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.throttle = AuthFailureThrottle(clock=lambda: self.now)

    def test_block_skips_verification_and_expires_without_extension(self):
        verify = Mock(return_value=False)
        for _ in range(4):
            self.assertEqual(self.throttle.authenticate("peer", verify), (False, None))
        self.assertEqual(self.throttle.authenticate("peer", verify), (False, 60))
        self.now += 0.25
        self.assertEqual(self.throttle.authenticate("peer", verify), (False, 60))
        self.now = 159.5
        self.assertEqual(self.throttle.authenticate("peer", verify), (False, 1))
        self.assertEqual(verify.call_count, 5)
        self.now = 160.0
        self.assertEqual(self.throttle.authenticate("peer", lambda: True), (True, None))

    def test_incomplete_failure_window_expires(self):
        for _ in range(4):
            self.throttle.authenticate("peer", lambda: False)
        self.now += 60
        self.assertEqual(
            self.throttle.authenticate("peer", lambda: False), (False, None)
        )

    def test_success_clears_failures_before_threshold(self):
        for _ in range(4):
            self.throttle.authenticate("peer", lambda: False)
        self.assertEqual(self.throttle.authenticate("peer", lambda: True), (True, None))
        for _ in range(4):
            self.assertEqual(
                self.throttle.authenticate("peer", lambda: False), (False, None)
            )

    def test_capacity_does_not_evict_active_blocks_and_recovers(self):
        throttle = AuthFailureThrottle(clock=lambda: self.now, max_clients=2)
        for _ in range(5):
            throttle.authenticate("blocked", lambda: False)
        throttle.authenticate("other", lambda: False)
        verify = Mock(return_value=False)
        for peer in ("new-1", "new-2", "new-3"):
            self.assertEqual(throttle.authenticate(peer, verify), (False, 60))
        verify.assert_not_called()
        self.assertEqual(throttle.authenticate("blocked", lambda: True), (False, 60))
        self.now += 60
        self.assertEqual(throttle.authenticate("new-1", lambda: True), (True, None))

    def test_concurrent_failures_cannot_bypass_threshold(self):
        verify = Mock(return_value=False)
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(
                lambda _: self.throttle.authenticate("peer", verify), range(24)
            ))
        self.assertEqual(verify.call_count, 5)
        self.assertEqual(results.count((False, None)), 4)
        self.assertEqual(results.count((False, 60)), 20)


class AuthThrottlingHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 100.0
        self.throttle = AuthFailureThrottle(clock=lambda: self.now)
        self.app = create_app(
            operator_settings=OperatorSettings(*AUTH), auth_throttle=self.throttle,
        )
        self.client = self.client_for("192.0.2.1")

    def client_for(self, peer):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(peer, 1234)),
            base_url="http://testserver",
        )
        self.addAsyncCleanup(client.aclose)
        return client

    async def block(self):
        response = None
        for _ in range(5):
            response = await self.client.get("/dashboard", auth=(AUTH[0], "wrong"))
        self.assertEqual(response.status_code, 429)
        return response

    async def test_cooldown_returns_retry_after_and_then_allows_valid_login(self):
        response = await self.block()
        self.assertEqual(response.headers["retry-after"], "60")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertTrue(response.headers.get("x-request-id"))
        self.assertNotIn("www-authenticate", response.headers)
        self.assertEqual((await self.client.get("/dashboard", auth=AUTH)).status_code, 429)
        self.now += 60
        self.assertEqual((await self.client.get("/dashboard", auth=AUTH)).status_code, 200)

    async def test_anonymous_navigation_keeps_basic_challenge_without_consuming_attempts(self):
        for _ in range(12):
            response = await self.client.get("/dashboard")
            self.assertEqual(response.status_code, 401)
            self.assertIn("Basic", response.headers["www-authenticate"])
        self.assertEqual((await self.client.get("/dashboard", auth=AUTH)).status_code, 200)

    async def test_malformed_headers_and_rotating_usernames_share_failure_limit(self):
        submissions = [
            {"Authorization": "Basic !!!"},
            {"Authorization": "Bearer invalid"},
            {"Authorization": "Basic !!!", "X-Forwarded-For": "192.0.2.2"},
        ]
        for headers in submissions:
            self.assertEqual(
                (await self.client.get("/dashboard", headers=headers)).status_code, 401
            )
        self.assertEqual(
            (await self.client.get("/dashboard", auth=("other-1", "wrong"))).status_code,
            401,
        )
        self.assertEqual(
            (await self.client.get("/dashboard", auth=("other-2", "wrong"))).status_code,
            429,
        )

    async def test_block_covers_routes_and_cannot_be_bypassed_with_forwarding_headers(self):
        await self.block()
        for path in ("/dashboard", "/docs", "/static/dashboard.js", "/accounts?limit=1"):
            response = await self.client.get(path, auth=AUTH, headers={
                "X-Forwarded-For": "192.0.2.99",
                "X-Real-IP": "192.0.2.98",
                "Forwarded": "for=192.0.2.97",
            })
            self.assertEqual(response.status_code, 429)

    async def test_other_peer_is_not_locked_out(self):
        await self.block()
        other = self.client_for("192.0.2.2")
        self.assertEqual((await other.get("/dashboard", auth=AUTH)).status_code, 200)

    async def test_ipv4_mapped_peer_cannot_bypass_ipv4_block(self):
        await self.block()
        mapped = self.client_for("::ffff:192.0.2.1")
        self.assertEqual((await mapped.get("/dashboard", auth=AUTH)).status_code, 429)

    async def test_health_remains_public_and_blocked_mutations_never_reach_service(self):
        await self.block()
        self.assertEqual((await self.client.get("/health")).status_code, 200)
        with patch("app.routes.posts.create_stored_post") as save:
            response = await self.client.post("/posts", auth=AUTH, json={"markdown": "Source."})
        self.assertEqual(response.status_code, 429)
        save.assert_not_called()
        self.assertEqual((await self.client.get("/dashboard")).status_code, 429)

    async def test_throttled_requests_do_not_log_password_or_authorization(self):
        with self.assertLogs("studio.requests", level="INFO") as captured:
            for _ in range(5):
                response = await self.client.get(
                    "/dashboard", auth=(AUTH[0], "private-throttled-password")
                )
        self.assertEqual(response.status_code, 429)
        logs = " ".join(captured.output)
        self.assertIn('"status": 429', logs)
        self.assertNotIn("private-throttled-password", logs)
        self.assertNotIn("authorization", logs.lower())
        self.assertNotIn(AUTH[0], response.text)

    async def test_configuration_failure_remains_503_without_consuming_attempts(self):
        app = create_app(auth_throttle=self.throttle)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.0.2.1", 1234)),
            base_url="http://testserver",
        ) as client:
            with patch(
                "app.security.operator_auth.load_operator_settings",
                side_effect=ConfigurationError("private-settings"),
            ):
                for _ in range(6):
                    response = await client.get("/dashboard", auth=AUTH)
                    self.assertEqual(response.status_code, 503)
                    self.assertNotIn("private-settings", response.text)
        self.assertEqual((await self.client.get("/dashboard", auth=AUTH)).status_code, 200)
