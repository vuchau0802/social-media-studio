"""Bounded, process-local throttling of failed operator credentials."""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock


@dataclass
class _Failures:
    count: int
    expires_at: float


class AuthFailureThrottle:
    """Serialize checks so concurrent failures cannot exceed the threshold.

    No credentials or submitted usernames are retained. A full table rejects
    untracked clients until a slot expires rather than evicting active blocks.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_clients: int = 1024,
    ):
        if type(max_clients) is not int or max_clients < 1:
            raise ValueError("Client capacity must be a positive integer.")
        self._clock = clock
        self._max_clients = max_clients
        self._clients: dict[str, _Failures] = {}
        self._lock = Lock()

    def authenticate(
        self,
        client: str,
        verify: Callable[[], bool],
        *,
        count_failure: bool = True,
    ) -> tuple[bool, int | None]:
        """Return (authenticated, retry_after); blocked requests skip verify."""
        with self._lock:
            now = self._clock()
            expired = [
                key for key, state in self._clients.items()
                if state.expires_at <= now
            ]
            for key in expired:
                del self._clients[key]

            state = self._clients.get(client)
            if state is not None and state.count >= 5:
                return False, max(1, math.ceil(state.expires_at - now))

            if state is None and len(self._clients) >= self._max_clients:
                retry_at = min(s.expires_at for s in self._clients.values())
                return False, max(1, math.ceil(retry_at - now))

            if verify():
                self._clients.pop(client, None)
                return True, None

            # Ordinary anonymous navigation must still prompt for Basic auth.
            if not count_failure:
                return False, None

            if state is None:
                state = _Failures(0, now + 60)
                self._clients[client] = state
            state.count += 1
            if state.count >= 5:
                state.expires_at = now + 60
                return False, 60
            return False, None
