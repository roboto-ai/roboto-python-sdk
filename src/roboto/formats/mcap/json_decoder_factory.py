# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import functools
import json
import types
import typing

from mcap.decoder import (
    DecoderFactory as McapDecoderFactory,
)
from mcap.records import Schema
from mcap.well_known import MessageEncoding

from ...compat import import_optional_dependency


def _resolve_jiter() -> typing.Optional[types.ModuleType]:
    """Return the ``jiter`` module, or ``None`` when it is not installed.

    ``jiter`` ships in the ``analytics`` extra. It is looked up when a decoder is built rather than at import, so
    importing this module never imports ``jiter``. It is found by name, so any installation of ``jiter`` switches it
    on, whether or not the extra put it there.
    """
    return import_optional_dependency("jiter", "analytics", errors="ignore")


def _decode_with_jiter(jiter: types.ModuleType, data: bytes) -> typing.Any:
    """Parse ``data`` with ``jiter``, returning what ``json.loads`` returns for it.

    ``jiter.from_json`` is called with its defaults, which keep integers of any size exact and accept the ``NaN``,
    ``Infinity``, and ``-Infinity`` tokens. When it raises ``ValueError``, the payload is parsed again with
    ``json.loads`` on the decoded string. That covers the inputs ``jiter`` refuses and ``json.loads`` accepts (a lone
    surrogate written as a ``\\u`` escape, and nesting deeper than ``jiter``'s limit), and it makes invalid input raise
    the errors ``json.loads`` raises. ``TypeError``, which ``jiter`` raises for a buffer that is not ``bytes``, is not
    caught: the ``mcap`` reader passes ``bytes``.
    """
    try:
        return jiter.from_json(data)
    except ValueError:
        return _decode_with_stdlib(data)


def _decode_with_stdlib(data: bytes) -> typing.Any:
    """Parse ``data`` with ``json.loads`` on the decoded string."""
    return json.loads(data.decode())


class JsonDecoderFactory(McapDecoderFactory):
    """Decoder factory that decodes JSON-encoded MCAP messages to the Python objects ``json.loads`` returns.

    The SDK's own code uses it; to read messages from an MCAP file, use :py:class:`~roboto.formats.mcap.McapReader`
    instead. Decoding uses ``jiter`` whenever it is installed (the ``analytics`` extra installs it), and the standard
    library ``json`` module otherwise. The result is the same either way, including for the non-standard ``NaN``,
    ``Infinity``, and ``-Infinity`` tokens and for integers of any size.
    """

    def decoder_for(
        self, message_encoding: str, schema: typing.Optional[Schema]
    ) -> typing.Optional[typing.Callable[[bytes], typing.Any]]:
        """Build a function that decodes one JSON-encoded message, or return ``None`` for any other encoding.

        The ``mcap`` library's reader calls this to get a decoder for a channel's messages.

        Args:
            message_encoding: Message encoding of the channel. Only ``json`` gets a decoder.
            schema: Ignored. JSON messages decode without a schema.

        Raises:
            json.JSONDecodeError: A message is not valid JSON. Raised when the returned function is called.
            UnicodeDecodeError: A message is not valid UTF-8. Raised when the returned function is called.
        """
        if message_encoding != MessageEncoding.JSON:
            return None

        jiter = _resolve_jiter()
        if jiter is None:
            return _decode_with_stdlib
        return functools.partial(_decode_with_jiter, jiter)
