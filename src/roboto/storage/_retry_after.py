# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import collections.abc
import email.utils
import random
import threading
import time
import typing

RETRY_AFTER_STATUSES = frozenset({413, 429, 503})
"""HTTP statuses whose ``Retry-After`` header ``RetryAfterWaits`` waits for."""

# Number of seconds a request is sent again for, counted from the first answer that asks it to wait. A server that
# rate limits many clients at once can ask the same request to wait many times, a minute or so each time.
_RETRY_AFTER_BUDGET_S = 15 * 60

# Longest wait between two checks of whether the process is stopping.
_STOP_CHECK_INTERVAL_S = 1.0

_NEVER_SET = threading.Event()


def _retry_after_s(status: int, headers: collections.abc.Mapping[str, str]) -> typing.Optional[float]:
    """Return how many seconds a 413, 429 or 503 answer asks the client to wait, or ``None`` if it asks no wait.

    ``Retry-After`` holds either a number of seconds or an HTTP date; a value that is neither asks no wait.
    """
    if status not in RETRY_AFTER_STATUSES:
        return None
    value = headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        retry_at = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, retry_at.timestamp() - time.time())


class RetryAfterWaits:
    """Waits before one request is sent again, each as long as a 413, 429 or 503 answer's ``Retry-After`` asks.

    The request is sent again for up to 15 minutes from the first such answer; no wait runs past that. A wait ends
    early, and the request is not sent again, once ``stop`` is set or the process's main thread has ended, so that
    an interrupted process exits.

    Args:
        stop: Event that ends every wait once set. ``None`` ends waits only when the main thread ends.
    """

    def __init__(self, stop: typing.Optional[threading.Event] = None) -> None:
        self.__stop = stop or _NEVER_SET
        self.__deadline: typing.Optional[float] = None

    def wait(self, status: int, headers: collections.abc.Mapping[str, str]) -> bool:
        """Wait as long as the answer asks and return ``True``, or return ``False`` when the request is not to be
        sent again: the answer asks no wait, the 15 minutes have passed, or the process is stopping.

        The wait is the answer's ``Retry-After`` plus up to a tenth of it more, at most a second, so that clients
        told to wait together do not all send again at once.
        """
        retry_after_s = _retry_after_s(status, headers)
        if retry_after_s is None:
            return False
        now = time.monotonic()
        if self.__deadline is None:
            self.__deadline = now + _RETRY_AFTER_BUDGET_S
        left_s = self.__deadline - now
        if left_s <= 0:
            return False
        jitter_s = random.uniform(0, min(1.0, retry_after_s / 10))
        return self.__sleep(min(retry_after_s + jitter_s, left_s))

    def __sleep(self, seconds: float) -> bool:
        """Sleep ``seconds`` and return ``True``, or return ``False`` as soon as the process is stopping."""
        wake_at = time.monotonic() + seconds
        while True:
            if self.__stop.is_set() or not threading.main_thread().is_alive():
                return False
            left_s = wake_at - time.monotonic()
            if left_s <= 0:
                return True
            self.__stop.wait(min(left_s, _STOP_CHECK_INTERVAL_S))
