import unittest

from app.generators.grounding import validate_numeric_grounding


class NumericGroundingTests(unittest.TestCase):
    def test_rejects_invented_number(self):
        self.assertTrue(validate_numeric_grounding("Reliable workflows.", "Used by 500 teams."))

    def test_rejects_percentage_from_plain_number(self):
        self.assertTrue(validate_numeric_grounding("We interviewed 25 teams.", "Growth was 25%."))

    def test_rejects_plain_number_from_percentage(self):
        self.assertTrue(validate_numeric_grounding("Growth was 25%.", "We interviewed 25 teams."))

    def test_accepts_equivalent_numeric_formatting(self):
        self.assertEqual(validate_numeric_grounding(
            "1,000 teams; 25.00 percent growth.", "1000 teams; 25% growth."
        ), [])

    def test_preserves_negative_sign_and_decimal_precision(self):
        self.assertTrue(validate_numeric_grounding("Change: -2.5%.", "Change: 2.5%."))
        self.assertTrue(validate_numeric_grounding("Value: 1.25.", "Value: 1.2."))

    def test_numbers_are_not_matched_by_substring(self):
        self.assertTrue(validate_numeric_grounding("2026 records.", "26 records."))

    def test_accepts_number_free_caption(self):
        self.assertEqual(validate_numeric_grounding("Reliable workflows.", "Workflow lessons."), [])

    def test_presence_does_not_prove_context(self):
        # Deliberately document the guard's limit: human review is still required.
        self.assertEqual(validate_numeric_grounding(
            "5 users reported 20 bugs.", "20 users reported 5 bugs."
        ), [])
