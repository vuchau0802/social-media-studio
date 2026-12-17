import unittest

from app.generator import generate_variants
from app.profiles import validate_variant


class CaptionGeneratorTests(unittest.TestCase):
    def test_default_preserves_existing_captions_and_order(self):
        self.assertEqual(generate_variants("# Article!\n\nUseful\tlessons."), [
            {"platform": "mock_x", "text": "From the blog: Article Useful lessons. #Blog"},
            {
                "platform": "mock_linkedin",
                "text": "From our latest article:\n\nArticle Useful lessons.\n\n#Insights",
            },
            {
                "platform": "mastodon",
                "text": "Sharing an excerpt from our blog:\n\nArticle Useful lessons.\n\n#Blog",
            },
        ])

    def test_long_unicode_source_respects_every_platform_profile(self):
        drafts = generate_variants("Reliable café workflows 日本語 " * 100)
        self.assertEqual(len(drafts), 3)
        for draft in drafts:
            with self.subTest(platform=draft["platform"]):
                self.assertEqual(validate_variant(draft["platform"], draft["text"]), [])
                self.assertTrue(draft["text"].endswith(
                    "#Insights" if draft["platform"] == "mock_linkedin" else "#Blog"
                ))

    def test_alternative_provider_receives_original_source(self):
        class RecordingGenerator:
            def generate(self, markdown):
                self.source = markdown
                return [{"platform": "mock_x", "text": "Alternative caption."}]

        provider = RecordingGenerator()
        result = generate_variants("# Original!\n\nSource.", generator=provider)
        self.assertEqual(provider.source, "# Original!\n\nSource.")
        self.assertEqual(result, [{"platform": "mock_x", "text": "Alternative caption."}])

    def test_provider_failure_is_not_silently_replaced_with_templates(self):
        class FailingGenerator:
            def generate(self, markdown):
                raise RuntimeError("Generation unavailable")

        with self.assertRaisesRegex(RuntimeError, "Generation unavailable"):
            generate_variants("Article.", generator=FailingGenerator())
