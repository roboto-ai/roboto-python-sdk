# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import collections.abc
import functools
import logging
import typing

from ...association import AssociationType
from ...compat import import_optional_dependency
from ...compat.memory import LARGE_READ_BYTES, release_freed_memory
from ...formats.mcap import McapReader
from ...formats.mcap._prefetch import prefetch_window
from ...http import RobotoClient
from ...logging import default_logger
from ...storage import HttpRangeReader, as_io_bytes
from .mcap_arrow_frame import read_frame
from .record import (
    MessagePathRepresentationMapping,
    RepresentationStorageFormat,
)
from .topic_reader import Timestamp, TopicReader

if typing.TYPE_CHECKING:
    import pandas  # pants: no-infer-dep

logger = default_logger()


def _merge_into(target: dict[str, typing.Any], source: dict[str, typing.Any]) -> None:
    """Copy ``source``'s fields into ``target``, merging the dictionaries that both hold under the same key.

    A topic's files can each store part of one struct, such as ``wrist.side`` in one file and ``wrist.cam`` in another.
    Any other value under a key that both hold, lists included, is replaced by ``source``'s.
    """
    for key, value in source.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            _merge_into(existing, value)
        else:
            target[key] = value


class SignedUrlResolver(typing.Protocol):
    """Callable that turns a file's ID into a signed URL its contents can be downloaded from."""

    def __call__(self, file_id: str) -> str:
        """Return a signed download URL for the file with this ID.

        Args:
            file_id: ID of the file to download, beginning with ``fl_``.
        """
        ...


class RobotoClientUrlResolver:
    """``SignedUrlResolver`` that fetches each URL from Roboto.

    :py:meth:`~roboto.domain.topics.Topic.get_data` fetches MCAP files' signed URLs through it, so most code never
    calls it. ``McapTopicReader`` builds one when it is given a ``roboto_client`` and no ``signed_url_resolver``.
    """

    def __init__(self, roboto_client: RobotoClient):
        self.__roboto_client = roboto_client

    def __call__(self, file_id: str) -> str:
        signed_url_response = self.__roboto_client.get(f"v1/files/{file_id}/signed-url")
        return signed_url_response.to_dict(json_path=["data", "url"])


class McapTopicReader(TopicReader):
    """Reader of topic data stored in MCAP files.

    The SDK's own code uses it; to read topic data, use the ``get_data`` or ``get_data_as_df`` methods
    of :py:class:`~roboto.domain.topics.Topic`, :py:class:`~roboto.domain.topics.MessagePath` or
    :py:class:`~roboto.domain.events.Event` instead.

    Reads each file with HTTP range requests, so it downloads only the chunks that hold the requested messages
    rather than the whole file.

    Args:
        roboto_client: Client to make requests to Roboto with, to fetch each file's signed URL from
            ``v1/files/{file_id}/signed-url``. Ignored when ``signed_url_resolver`` is given.
        signed_url_resolver: Callable that returns a signed download URL for a file ID. Takes precedence over
            ``roboto_client``. Called again for a file whose URL expires during a read; a resolver that returns the
            same URL again makes the read raise :py:class:`~roboto.storage.SignedUrlExpiredError`.

    Raises:
        ValueError: Neither ``roboto_client`` nor ``signed_url_resolver`` is given.
    """

    __signed_url_resolver: SignedUrlResolver

    @staticmethod
    def accepts(
        message_paths_to_representations: collections.abc.Iterable[MessagePathRepresentationMapping],
    ) -> bool:
        """Return whether every mapping's representation is stored as MCAP, and so whether this reader can read it.

        An empty iterable returns ``True``.
        """
        for mapping in message_paths_to_representations:
            if mapping.representation.storage_format != RepresentationStorageFormat.MCAP:
                return False
        return True

    def __init__(
        self,
        roboto_client: typing.Optional[RobotoClient] = None,
        signed_url_resolver: typing.Optional[SignedUrlResolver] = None,
    ):
        if signed_url_resolver is not None:
            self.__signed_url_resolver = signed_url_resolver
        elif roboto_client is not None:
            self.__signed_url_resolver = RobotoClientUrlResolver(roboto_client)
        else:
            raise ValueError("Either roboto_client or signed_url_resolver must be provided")

    def get_data(
        self,
        message_paths_to_representations: collections.abc.Iterable[MessagePathRepresentationMapping],
        start_time: typing.Optional[int] = None,
        end_time: typing.Optional[int] = None,
        timestamp_message_path_representation_mapping: typing.Optional[MessagePathRepresentationMapping] = None,
        topic_name: typing.Optional[str] = None,
    ) -> collections.abc.Generator[tuple[Timestamp, dict[str, typing.Any]], None, None]:
        """Yield ``(log_time, record)`` pairs from the mappings' MCAP files in log-time order.

        Each record merges, from every file whose next message has that log time, that message's fields at the
        requested message paths. Nested dictionaries are merged key by key, so a record keeps every field of a struct
        whose fields are stored in different files. When several files hold any other value at the same path, lists
        included, the record takes it from the last of them in ``message_paths_to_representations``.

        Args:
            message_paths_to_representations: Message paths to read. Each
                :py:class:`~roboto.domain.topics.MessagePathRepresentationMapping` pairs message paths with the
                representation whose MCAP file stores them. A mapping whose representation does not belong to a file
                is skipped with a logged warning.
            start_time: Inclusive start of the log-time range, in nanoseconds. ``None`` leaves the range unbounded
                below.
            end_time: Exclusive end of the log-time range, in nanoseconds. ``None`` leaves the range unbounded above.
            timestamp_message_path_representation_mapping: Ignored: each record's timestamp is the log time of the
                messages it merges.
            topic_name: Topic whose MCAP channels to read. ``None`` reads every channel.

        Yields:
            ``(log_time, record)`` tuples: the log time in nanoseconds and the merged record.

        Raises:
            RobotoInternalException: ``topic_name`` is given and a file's summary lists no channel on that topic.
                It surfaces on the first iteration.
        """
        http_readers = _HttpReaderPool(self.__signed_url_resolver)
        try:
            yield from self.__merged_records(
                list(message_paths_to_representations), start_time, end_time, topic_name, http_readers
            )
        finally:
            http_readers.close()

    def get_data_as_df(
        self,
        message_paths_to_representations: collections.abc.Iterable[MessagePathRepresentationMapping],
        start_time: typing.Optional[int] = None,
        end_time: typing.Optional[int] = None,
        timestamp_message_path_representation_mapping: typing.Optional[MessagePathRepresentationMapping] = None,
    ) -> tuple[pandas.Series, pandas.DataFrame]:
        """Fetch the mappings' data as a series of log times and a data frame with one row per log time.

        Reads every channel of each file. Reads the files as Arrow columns, with the columns, dtypes and cells
        :py:func:`~roboto.domain.topics.mcap_arrow_frame.read_frame` describes. When ``read_frame`` cannot read
        them, flattens the records ``get_data`` yields with ``pandas.json_normalize`` instead, over the same open
        readers; chunks ``read_frame`` had already read are downloaded again. Either way nested fields become columns
        with dot-delimited names, such as ``pose.position.x``, and rows merge the files' messages by log time as
        ``get_data`` does.

        Args:
            message_paths_to_representations: Message paths to read, as for ``get_data``.
            start_time: Inclusive start of the log-time range, in nanoseconds. ``None`` leaves the range unbounded
                below.
            end_time: Exclusive end of the log-time range, in nanoseconds. ``None`` leaves the range unbounded above.
            timestamp_message_path_representation_mapping: Ignored: each row's timestamp is the log time of the
                messages it merges.

        Returns:
            ``(log_times, records)``: the log time of each row in nanoseconds and a data frame with one row per merged
            record.

        Raises:
            ImportError: The ``roboto[analytics]`` extra is not installed.
        """
        pd = import_optional_dependency("pandas", "analytics")
        mappings = list(message_paths_to_representations)
        http_readers = _HttpReaderPool(self.__signed_url_resolver)
        try:
            frame = read_frame(mappings, http_readers.get, start_time=start_time, end_time=end_time)
            if frame is not None:
                return frame
            records = list(self.__merged_records(mappings, start_time, end_time, None, http_readers))
        finally:
            http_readers.close()

        return pd.Series([log_time for log_time, _ in records]), pd.json_normalize(
            data=[record for _, record in records]
        )

    def __merged_records(
        self,
        mappings: list[MessagePathRepresentationMapping],
        start_time: typing.Optional[int],
        end_time: typing.Optional[int],
        topic_name: typing.Optional[str],
        http_readers: _HttpReaderPool,
    ) -> collections.abc.Generator[tuple[Timestamp, dict[str, typing.Any]], None, None]:
        """Yield the merged records ``get_data`` describes, reading each mapping's file through ``http_readers``."""
        mcap_readers: list[McapReader] = []
        for index, message_path_repr_map in enumerate(mappings):
            association = message_path_repr_map.representation.association

            if association.association_type != AssociationType.File:
                logger.warning(
                    "Unable to get data for message paths %r (not a file association)",
                    [record.message_path for record in message_path_repr_map.message_paths],
                )
                continue

            http_reader = http_readers.get(index, association.association_id)
            prefetch_window(http_reader, start_time=start_time, end_time=end_time, topic_name=topic_name)
            mcap_readers.append(
                McapReader(
                    stream=as_io_bytes(http_reader),
                    fields=[record.to_field_selection() for record in message_path_repr_map.message_paths],
                    start_time=start_time,
                    end_time=end_time,
                    topic_name=topic_name,
                )
            )

        if logger.isEnabledFor(logging.DEBUG):
            for reader in mcap_readers:
                logger.debug(
                    "Reader will pick %r fields from data",
                    reader.field_paths,
                )

        while any(reader.has_next for reader in mcap_readers):
            full_record: dict[str, typing.Any] = {}
            log_time = min(reader.next_envelope_timestamp.log_time for reader in mcap_readers)
            for reader in mcap_readers:
                if reader.next_message_is_time_aligned(log_time):
                    decoded_message = reader.next()
                    if decoded_message is None:
                        continue
                    _merge_into(full_record, decoded_message.to_dict())

            yield log_time, full_record


class _HttpReaderPool:
    """The open ``HttpRangeReader`` of each mapping of one read, so that a second pass over a file reuses its reader.

    The second pass sends no opening requests and reads the summary from the reader's cache; chunks the first pass
    streamed are downloaded again.

    Keyed by the mapping's position, not its file: two mappings of one file each get a reader, since readers keep a
    position and two MCAP readers cannot share one.
    """

    def __init__(self, signed_url_resolver: SignedUrlResolver):
        self.__signed_url_resolver = signed_url_resolver
        self.__readers: dict[int, HttpRangeReader] = {}

    def get(self, index: int, file_id: str) -> HttpRangeReader:
        """Return the reader of the mapping at ``index``, which stores its data in file ``file_id``, opening it once."""
        reader = self.__readers.get(index)
        if reader is None:
            reader = HttpRangeReader(
                self.__signed_url_resolver(file_id),
                url_refresher=functools.partial(self.__signed_url_resolver, file_id),
            )
            self.__readers[index] = reader
        return reader

    def close(self) -> None:
        """Close every reader, then return freed memory to the operating system after a large read."""
        for reader in self.__readers.values():
            reader.close()
        if sum(reader.downloaded_bytes for reader in self.__readers.values()) >= LARGE_READ_BYTES:
            release_freed_memory()
