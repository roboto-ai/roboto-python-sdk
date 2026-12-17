# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import typing

from ...storage import HttpRangeReader
from ._prefetch import prefetch_window


def open_for_window(
    signed_url: str,
    start_time: typing.Optional[int] = None,
    end_time: typing.Optional[int] = None,
    topic_name: typing.Optional[str] = None,
    url_refresher: typing.Optional[typing.Callable[[], str]] = None,
) -> HttpRangeReader:
    """Open an MCAP file at a URL for reading, prefetching only the chunks in a log-time window and on one topic.

    :py:meth:`~roboto.domain.topics.Topic.get_data` opens MCAP files through it, so most code never calls it.

    Reads the file's summary section, then starts prefetching in parallel each chunk whose log-time range, as its chunk
    index records it, overlaps ``[start_time, end_time)`` and, given a ``topic_name``, whose chunk index lists a
    message index for a channel on that topic. The chunks download as reads approach them, in order of their first
    log time, then of their position in the file, as a reader of messages in log-time order reads them; at most a
    bounded number of their bytes are held at once, and a read of a chunk not yet downloaded waits for it. A file with
    no summary section or no chunk index opens with no chunk prefetched, and so does a file whose summary section is
    damaged or too large to read; :py:class:`~roboto.formats.mcap.McapReader` reads it as it reads any other stream,
    and raises on reading it when it cannot.

    When a chunk's download fails, the read that reaches the chunk raises the request's exception, of a type listed
    under ``Raises``, after the chunks before it are read intact. This function raises only for the requests that
    open the file and read its summary.

    Given a ``topic_name``, a chunk whose index lists no message indexes is not prefetched, since the index does not
    show which topics the chunk holds; its bytes are downloaded when it is read.

    Chunks are selected by log time only. To select messages by another timestamp, pass no bounds, which prefetches
    every chunk, and filter the messages after decoding them.

    Args:
        signed_url: URL of the MCAP file, such as a signed download URL. The server must answer HTTP ``Range``
            requests.
        start_time: Inclusive start of the window, in nanoseconds of message log time. ``None`` leaves the window
            open at the start.
        end_time: Exclusive end of the window, in the same form. ``None`` leaves the window open at the end.
        topic_name: Topic whose chunks to prefetch. ``None`` prefetches the chunks of every topic.
        url_refresher: Function called with no arguments when the server refuses ``signed_url`` as expired, which
            returns a fresh URL of the same file, as :py:class:`~roboto.storage.HttpRangeReader` describes. ``None``
            raises :py:class:`~roboto.storage.SignedUrlExpiredError` at the first such refusal.

    Returns:
        :py:class:`~roboto.storage.HttpRangeReader` over the file, positioned at its first byte. You own the returned
        reader: close it with :py:meth:`~roboto.storage.HttpRangeReader.close`, or use it as a context manager.

    Raises:
        roboto.storage.SignedUrlExpiredError: The server refuses a request because the URL, or the credentials that
            signed it, expired, and no ``url_refresher`` is given or the server refuses the fresh URL too. Reads of the
            returned reader raise it the same way.
        OSError: A response has an HTTP error status or holds bytes other than the ones requested, or the server
            sends no ``Content-Range`` header with the file's size.
        urllib3.exceptions.MaxRetryError: A request still fails with a network error after 3 retries.
    """
    http_reader = HttpRangeReader(signed_url, url_refresher=url_refresher)
    try:
        prefetch_window(http_reader, start_time=start_time, end_time=end_time, topic_name=topic_name)
        return http_reader
    except BaseException:
        # A caller whose call raised has no reader to close, so close its connections on any exception, then
        # re-raise it.
        http_reader.close()
        raise
