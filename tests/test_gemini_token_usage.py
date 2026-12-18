import unittest

from app.generators.gemini import (
    GeminiTokenUsage,
    parse_token_usage,
)


class GeminiTokenUsageTests(unittest.TestCase):
    def test_reads_input_output_and_thinking_separately(self):
        result = parse_token_usage({
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 80,
                "thoughtsTokenCount": 30,
            },
        })

        self.assertEqual(result, GeminiTokenUsage(120, 80, 30))

    def test_missing_metadata_is_unknown(self):
        self.assertIsNone(parse_token_usage({}))

    def test_missing_thinking_count_defaults_to_zero(self):
        result = parse_token_usage({
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 80,
            },
        })

        self.assertEqual(result, GeminiTokenUsage(120, 80, 0))

    def test_invalid_counts_are_rejected(self):
        for value in (-1, True, "100", 1.5, 1_000_000_001):
            with self.subTest(value=value):
                self.assertIsNone(parse_token_usage({
                    "usageMetadata": {
                        "promptTokenCount": value,
                    },
                }))

    def test_invalid_metadata_is_unknown(self):
        for metadata in (None, [], "invalid"):
            with self.subTest(metadata=metadata):
                self.assertIsNone(parse_token_usage({
                    "usageMetadata": metadata,
                }))