import unittest

from app.security.oauth import create_oauth_secrets, pkce_challenge


class OAuthSecurityTests(unittest.TestCase):
    def test_pkce_matches_rfc7636_test_vector(self):
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"

        self.assertEqual(
            pkce_challenge(verifier),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )

    def test_generated_secrets_have_valid_format(self):
        flow = create_oauth_secrets()

        for value in (
            flow.state,
            flow.browser_binding,
            flow.code_verifier,
        ):
            self.assertEqual(len(value), 43)
            self.assertRegex(value, r"^[A-Za-z0-9_-]+$")

        self.assertEqual(len(flow.code_challenge), 43)
        self.assertNotIn("=", flow.code_challenge)

    def test_flows_use_independent_secrets(self):
        first = create_oauth_secrets()
        second = create_oauth_secrets()

        values = {
            first.state,
            first.browser_binding,
            first.code_verifier,
            second.state,
            second.browser_binding,
            second.code_verifier,
        }
        self.assertEqual(len(values), 6)

    def test_repr_does_not_expose_secrets(self):
        flow = create_oauth_secrets()

        for value in (
            flow.state,
            flow.browser_binding,
            flow.code_verifier,
        ):
            self.assertNotIn(value, repr(flow))

    def test_invalid_verifiers_are_rejected(self):
        for value in (
            "",
            "a" * 42,
            "a" * 129,
            "a" * 42 + "!",
            "é" * 43,
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    pkce_challenge(value)