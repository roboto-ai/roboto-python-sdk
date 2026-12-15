# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import typing

from ...exceptions import RobotoConflictException
from ..terminal import print_error_and_exit

UNCHANGED_RELEASE_ERROR_CODE = "ActionVersionContentConflict"
"""The error code Roboto answers a release with when the action's latest version already runs exactly its content."""


def report_release_conflict(conflict: RobotoConflictException, action_name: str) -> None:
    """Report a release Roboto refused with a conflict.

    A release that changes nothing is not a failure: this prints that there is nothing to publish and returns. Any
    other conflict, such as a version number the action has already used, prints Roboto's message and exits with
    status 1.

    Args:
        conflict: The conflict publishing the release raised.
        action_name: Name of the action the release was for.
    """
    error_code, message = _error_of(conflict)
    if error_code == UNCHANGED_RELEASE_ERROR_CODE:
        print(f"Action '{action_name}' already runs this release; nothing to publish.")
        return
    print_error_and_exit(message)


def _error_of(conflict: RobotoConflictException) -> tuple[typing.Optional[str], str]:
    """Return the error code and message of the envelope Roboto answered with.

    The SDK has no exception class for a release conflict's error code, so the conflict holds the whole envelope,
    ``{"error": {"error_code": ..., "message": ...}}``, as its message.
    """
    body: typing.Any = conflict.message
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        error_code = error.get("error_code")
        return (error_code if isinstance(error_code, str) else None), error["message"]
    return None, str(body)
