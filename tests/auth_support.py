"""Dummy credentials for HTTP tests; authentication still runs normally."""

from app.config import OperatorSettings
from app.main import create_app

TEST_AUTH = ("test-operator", "dummy-operator-password-for-tests-only")
app = create_app(operator_settings=OperatorSettings(*TEST_AUTH))
