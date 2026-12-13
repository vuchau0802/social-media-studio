import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class TokenCipher:
    def __init__(self, key: bytes):
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("Token encryption requires a 32-byte key.")

        self._cipher = AESGCM(key)

    @staticmethod
    def _associated_data(context: str) -> bytes:
        if not isinstance(context, str) or not context.strip():
            raise ValueError("Token context must contain text.")

        return b"social-studio:token:v1:" + context.encode("utf-8")

    def encrypt(self, token: str, context: str) -> str:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Token must contain text.")

        associated_data = self._associated_data(context)
        nonce = os.urandom(12)

        ciphertext = self._cipher.encrypt(
            nonce,
            token.encode("utf-8"),
            associated_data,
        )

        payload = base64.urlsafe_b64encode(
            nonce + ciphertext
        ).decode("ascii")

        return f"v1.{payload}"

    def decrypt(self, envelope: str, context: str) -> str:
        associated_data = self._associated_data(context)

        try:
            if not isinstance(envelope, str) or not envelope.startswith("v1."):
                raise ValueError("Invalid envelope.")

            payload = base64.b64decode(
                envelope[3:].encode("ascii"),
                altchars=b"-_",
                validate=True,
            )

            if len(payload) < 29:
                raise ValueError("Invalid envelope.")

            plaintext = self._cipher.decrypt(
                payload[:12],
                payload[12:],
                associated_data,
            )

            return plaintext.decode("utf-8")
        except (InvalidTag, binascii.Error, ValueError, UnicodeError):
            raise ValueError("Unable to decrypt stored token.") from None