import socket
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from app import database
from auth_support import app, TEST_AUTH
from app.services.url_ingestion import MAX_SOURCE_BYTES

PUBLIC_IP = "93.184.216.34"


@contextmanager
def source_response(handler, resolver=None):
    client_class = httpx.Client
    transport = httpx.MockTransport(handler)
    if resolver is None:
        resolver = lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
        ]
    with patch("app.services.url_ingestion.socket.getaddrinfo", side_effect=resolver), patch(
        "app.services.url_ingestion.httpx.Client",
        side_effect=lambda **options: client_class(transport=transport, **options),
    ):
        yield


class URLIngestionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        original_path = database.DB_PATH
        self.addCleanup(setattr, database, "DB_PATH", original_path)
        database.DB_PATH = Path(directory.name) / "url-ingestion.db"
        database.init_db()

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            auth=TEST_AUTH,
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        )
        self.addAsyncCleanup(self.client.aclose)

    def post_count(self):
        with database.connect_db() as connection:
            return connection.execute("SELECT COUNT(*) FROM posts").fetchone()[0]

    async def ingest(self, url="https://blog.example/article"):
        return await self.client.post("/posts", json={"url": url})

    async def test_html_is_extracted_stored_and_used_without_refetching(self):
        def respond(request):
            self.assertEqual(request.url.host, PUBLIC_IP)
            self.assertEqual(request.headers["Host"], "blog.example")
            self.assertEqual(request.extensions["sni_hostname"], "blog.example")
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text="""
                <html><head><title>Site title</title></head><body>
                <nav>Navigation</nav><article><h1>Source title</h1>
                <p>Hello <strong>world</strong> &amp; readers.</p>
                <script>private_script()</script></article><footer>Footer</footer>
                </body></html>
            """)

        with source_response(respond):
            response = await self.ingest()
        self.assertEqual(response.status_code, 201, response.text)
        post_id = response.json()["id"]
        post = (await self.client.get(f"/posts/{post_id}")).json()
        self.assertEqual(post["source_url"], "https://blog.example/article")
        self.assertIn("Source title", post["markdown"])
        self.assertIn("Hello world & readers.", post["markdown"])
        for excluded in ("Navigation", "private_script", "Footer", "Site title", "<strong>"):
            self.assertNotIn(excluded, post["markdown"])

        with patch("app.services.posts.fetch_post_url", side_effect=AssertionError("Unexpected refetch")):
            drafts = await self.client.post(f"/posts/{post_id}/variants")
        self.assertEqual(drafts.status_code, 201)
        self.assertEqual(len(drafts.json()), 3)

    async def test_markdown_input_remains_supported(self):
        response = await self.client.post("/posts", json={"markdown": "# Original\n\nArticle text."})
        self.assertEqual(response.status_code, 201)
        post = (await self.client.get(f"/posts/{response.json()['id']}")).json()
        self.assertEqual(post["markdown"], "# Original\n\nArticle text.")
        self.assertIsNone(post["source_url"])

    async def test_exactly_one_valid_source_is_required(self):
        payloads = [
            {}, {"markdown": None}, {"markdown": "   "}, {"url": "not-a-url"},
            {"url": "file:///etc/passwd"},
            {"markdown": "Article", "url": "https://blog.example/article"},
        ]
        with patch("app.services.posts.fetch_post_url") as fetch:
            for payload in payloads:
                with self.subTest(payload=payload):
                    response = await self.client.post("/posts", json=payload)
                    self.assertEqual(response.status_code, 422)
        fetch.assert_not_called()
        self.assertEqual(self.post_count(), 0)

    async def test_redirect_is_revalidated_and_final_url_is_saved(self):
        hosts = []

        def resolve(host, port, **kwargs):
            hosts.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]

        def respond(request):
            if request.url.path == "/article":
                return httpx.Response(302, headers={"Location": "https://other.example/final"})
            self.assertEqual(request.headers["Host"], "other.example")
            return httpx.Response(200, headers={"Content-Type": "text/markdown"}, text="# Final article")

        with source_response(respond, resolve):
            response = await self.ingest()
        self.assertEqual(response.status_code, 201, response.text)
        post = (await self.client.get(f"/posts/{response.json()['id']}")).json()
        self.assertEqual(post["source_url"], "https://other.example/final")
        self.assertEqual(hosts, ["blog.example", "other.example"])

    async def test_private_addresses_and_mixed_dns_answers_are_rejected(self):
        for addresses in (["127.0.0.1"], ["169.254.169.254"], [PUBLIC_IP, "10.0.0.1"]):
            with self.subTest(addresses=addresses):
                resolver = lambda host, port, **kwargs: [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                    for address in addresses
                ]
                handler = Mock()
                with source_response(handler, resolver):
                    response = await self.ingest()
                self.assertEqual(response.status_code, 422)
                handler.assert_not_called()
        self.assertEqual(self.post_count(), 0)

    async def test_redirect_to_private_address_is_rejected(self):
        def resolve(host, port, **kwargs):
            ip = "127.0.0.1" if host == "internal.example" else PUBLIC_IP
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        handler = Mock(return_value=httpx.Response(302, headers={
            "Location": "http://internal.example/private",
        }))
        with source_response(handler, resolve):
            response = await self.ingest()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(handler.call_count, 1)

    async def test_embedded_credentials_are_rejected(self):
        handler = Mock()
        with source_response(handler):
            response = await self.ingest("https://user:secret@blog.example/article")
        self.assertEqual(response.status_code, 422)
        handler.assert_not_called()

    async def test_excessive_redirects_are_rejected(self):
        handler = Mock(return_value=httpx.Response(302, headers={"Location": "/article"}))
        with source_response(handler):
            response = await self.ingest()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(handler.call_count, 4)

    async def test_malformed_redirect_is_rejected_cleanly(self):
        with source_response(lambda request: httpx.Response(302, headers={"Location": "http://["})):
            response = await self.ingest()
        self.assertEqual(response.status_code, 422)

    async def test_unsupported_content_and_empty_articles_are_rejected(self):
        for content_type, content in (
            ("image/png", b"image"), ("text/html", b"<script>hidden()</script>"),
        ):
            with self.subTest(content_type=content_type):
                with source_response(lambda request: httpx.Response(
                    200, headers={"Content-Type": content_type}, content=content,
                )):
                    response = await self.ingest()
                self.assertEqual(response.status_code, 422)
        self.assertEqual(self.post_count(), 0)

    async def test_oversized_source_is_rejected_without_saving(self):
        with source_response(lambda request: httpx.Response(
            200, headers={"Content-Type": "text/plain"}, content=b"x" * (MAX_SOURCE_BYTES + 1),
        )):
            response = await self.ingest()
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.post_count(), 0)

    async def test_timeout_returns_504_without_saving(self):
        def respond(request):
            raise httpx.ReadTimeout("Private transport diagnostics", request=request)

        with source_response(respond):
            response = await self.ingest()
        self.assertEqual(response.status_code, 504)
        self.assertNotIn("Private", response.text)
        self.assertEqual(self.post_count(), 0)

    async def test_unavailable_source_returns_502_without_saving(self):
        with source_response(lambda request: httpx.Response(503)):
            response = await self.ingest()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.post_count(), 0)

    async def test_existing_markdown_rows_survive_source_url_migration(self):
        await self.client.post("/posts", json={"markdown": "Original article"})
        with database.connect_db() as connection:
            with connection:
                connection.execute("DROP TABLE schema_migrations")
                connection.execute("ALTER TABLE posts DROP COLUMN source_url")
        database.init_db()
        post = (await self.client.get("/posts/1")).json()
        self.assertEqual(post["markdown"], "Original article")
        self.assertIsNone(post["source_url"])
