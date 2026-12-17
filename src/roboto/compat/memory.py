# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import ctypes
import functools
import platform
import sys
import typing

LARGE_READ_BYTES = 64 * 1024 * 1024
"""Number of downloaded bytes at or above which a topic read calls ``release_freed_memory`` when it ends."""


@functools.cache
def _malloc_trim() -> typing.Optional[typing.Callable[[int], int]]:
    """Return glibc's ``malloc_trim``, or ``None`` when the process does not run on Linux with a glibc that has it."""
    if sys.platform != "linux" or platform.libc_ver()[0] != "glibc":
        return None
    malloc_trim = getattr(ctypes.CDLL(None), "malloc_trim", None)
    if malloc_trim is not None:
        malloc_trim.argtypes = [ctypes.c_size_t]
        malloc_trim.restype = ctypes.c_int
    return malloc_trim


def release_freed_memory() -> bool:
    """Return freed heap memory to the operating system, and report whether the platform allowed it.

    Only Linux with glibc allows it, through ``malloc_trim``; elsewhere the call does nothing and returns ``False``.
    The call holds each heap arena's lock while it runs, which can take a tenth of a second, so a thread allocating at
    that moment waits.
    """
    malloc_trim = _malloc_trim()
    if malloc_trim is None:
        return False
    malloc_trim(0)
    return True
