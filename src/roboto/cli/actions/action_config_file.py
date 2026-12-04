# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import pathlib
import warnings

from ...domain import actions
from ..terminal import print_warning
from ..validation import pydantic_validation_handler


def read_action_config(path: pathlib.Path, parseable_name: str) -> actions.ActionConfig:
    """Read an ``action.json``, printing each warning reading it emits as a ``[warning]`` line on stderr.

    Each warning prints once per read, whatever filters the process has set. A file that does not match
    :py:class:`~roboto.domain.actions.ActionConfig` prints its first validation error and exits the process.

    Args:
        path: Path to the ``action.json``.
        parseable_name: Name of the file in the validation error message.

    Raises:
        FileNotFoundError: No file exists at ``path``.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pydantic_validation_handler(parseable_name):
            config = actions.ActionConfig.from_file(path)
    for warning in caught:
        print_warning(str(warning.message))
    return config
