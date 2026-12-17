# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import typing

import mcap_codec

from ...logging import default_logger
from ...storage import HttpRangeReader

logger = default_logger()


def prefetch_window(
    http_reader: HttpRangeReader,
    start_time: typing.Optional[int] = None,
    end_time: typing.Optional[int] = None,
    topic_name: typing.Optional[str] = None,
) -> None:
    """Start prefetching into an open reader the chunks of its MCAP file in a log-time window and on one topic.

    Selects and streams chunks as ``open_for_window`` describes, then seeks the reader to its first byte. A chunk the
    reader's cache already holds is not downloaded again; the bytes of an earlier ``stream_ranges`` call are dropped,
    so its chunks are downloaded again. Raises as ``open_for_window`` does for the requests that read the summary; a
    failed chunk download raises from the read that reaches the chunk.
    """
    summary = _read_summary(http_reader)
    if summary is not None and summary.chunks:
        topic_channel_ids = (
            {channel.id for channel in summary.channels if channel.topic == topic_name}
            if topic_name is not None
            else None
        )
        # Stream each selected chunk's byte range separately, not one range from the first to the last: chunks
        # outside the window or on other topics can sit between selected ones in the file, and one range would
        # download them too.
        selected = []
        for chunk in summary.chunks:
            if start_time is not None and chunk.message_end_time < start_time:
                continue
            if end_time is not None and chunk.message_start_time >= end_time:
                continue
            if topic_channel_ids is not None and topic_channel_ids.isdisjoint(chunk.message_index_offsets):
                continue
            selected.append(chunk)

        # mcap.reader.SeekingReader reads chunks in this order when it reads messages in log-time order.
        selected.sort(key=lambda chunk: (chunk.message_start_time, chunk.offset))
        http_reader.stream_ranges([(chunk.offset, chunk.length) for chunk in selected])

    http_reader.seek(0)


def _read_summary(http_reader: HttpRangeReader) -> typing.Optional[mcap_codec.McapSummary]:
    """Read the summary section of the reader's MCAP file with its chunk indexes, or return ``None`` when it cannot.

    The codec asks first for the file's last 128 KiB, which the reader downloaded when it opened, so a summary that
    fits there costs no request. A file without a summary, with a damaged one, or with one past the codec's limits
    returns ``None``; ``McapReader`` then reads the file without an index, or raises as the mcap package does.
    """

    def read_bytes(offset: int, length: int) -> bytes:
        http_reader.seek(offset)
        return http_reader.read(length)

    try:
        return mcap_codec.read_mcap_summary(read_bytes, http_reader.size, chunks=True)
    except mcap_codec.CodecError as exc:
        logger.debug("Prefetching no chunk: the MCAP summary cannot be read (%s): %s", exc.code, exc)
        return None
