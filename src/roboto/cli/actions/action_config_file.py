# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import pathlib
import typing
import warnings

import pydantic

from ...domain import actions
from ..terminal import print_warning
from ..validation import pydantic_validation_handler


def read_action_config(
    path: pathlib.Path,
    parseable_name: str,
    executable: typing.Optional[actions.ActionConfigExecutable] = None,
) -> actions.ActionConfig:
    """Read an ``action.json``, printing each warning reading it emits as a ``[warning]`` line on stderr.

    Each warning prints once per read, whatever filters the process has set. A file that does not match
    :py:class:`~roboto.domain.actions.ActionConfig` prints its first validation error and exits the process.

    Args:
        path: Path to the ``action.json``.
        parseable_name: Name of the file in the validation error message.
        executable: The executable the command line gives the release in place of the file's, or ``None``. A legacy
            (v1) file ignores it.

    Raises:
        FileNotFoundError: No file exists at ``path``.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pydantic_validation_handler(parseable_name):
            if executable is None:
                config = actions.ActionConfig.from_file(path)
            else:
                if not path.exists():
                    raise FileNotFoundError(f"{path.name} not found: {path}")
                stated: typing.Any = pydantic.TypeAdapter(typing.Any).validate_json(path.read_text())
                if (
                    isinstance(stated, dict)
                    and stated.get("schema_version") in (2, 3)
                    and isinstance(release := stated.get("release"), dict)
                ):
                    stated["release"] = {**release, "executable": executable.model_dump(exclude_none=True)}
                config = actions.ActionConfig.model_validate(stated)
    for warning in caught:
        print_warning(str(warning.message))
    return config
