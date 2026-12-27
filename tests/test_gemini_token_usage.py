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

    def test_missing_thinking_count_stays_unknown(self):
        result = parse_token_usage({
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 80,
            },
        })

        self.assertEqual(result, GeminiTokenUsage(120, 80, None))

    def test_partial_metadata_preserves_known_zero_and_unknown_input(self):
        self.assertEqual(
            parse_token_usage({"usageMetadata": {"candidatesTokenCount": 0}}),
            GeminiTokenUsage(None, 0, None),
        )

    def test_invalid_field_does_not_discard_other_reported_counts(self):
        self.assertEqual(
            parse_token_usage({"usageMetadata": {
                "promptTokenCount": True, "candidatesTokenCount": 17,
            }}),
            GeminiTokenUsage(None, 17, None, metadata_valid=False),
        )

    def test_empty_metadata_is_unknown(self):
        self.assertIsNone(parse_token_usage({"usageMetadata": {}}))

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
