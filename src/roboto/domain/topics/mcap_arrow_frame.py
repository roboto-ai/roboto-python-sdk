# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import collections.abc
import typing

from ...association import AssociationType
from ...compat import import_optional_dependency
from ...env import mcap_decompression_threads
from ...logging import default_logger
from ...storage import HttpRangeReader
from .record import MessagePathRepresentationMapping

if typing.TYPE_CHECKING:
    import mcap_codec
    import numpy  # pants: no-infer-dep
    import pandas  # pants: no-infer-dep
    import pyarrow  # pants: no-infer-dep

logger = default_logger()

OpenReader = typing.Callable[[int, str], HttpRangeReader]
"""Function that takes a mapping's position and the ID of the mapping's file, and returns that mapping's open reader."""

_MESSAGE_ENCODINGS = frozenset({"ros1", "cdr", "protobuf"})
"""Message encodings ``read_frame`` reads. JSON and MessagePack channels are read message by message."""


class _Unsupported(Exception):
    """``read_frame`` cannot read the mappings' files; the message says why."""


class _FileRows(typing.NamedTuple):
    """One file's rows in the log-time range, in log-time order."""

    log_times: "numpy.ndarray"
    """Log time of each row, in nanoseconds, as int64."""

    values: "pyarrow.Table"
    """Selected fields of each row, nested structs flattened to dot-delimited column names, in schema order."""


def read_frame(
    mappings: collections.abc.Sequence[MessagePathRepresentationMapping],
    open_reader: OpenReader,
    start_time: typing.Optional[int] = None,
    end_time: typing.Optional[int] = None,
) -> typing.Optional[tuple[pandas.Series, pandas.DataFrame]]:
    """Read the mappings' MCAP files into ``(log_times, frame)``, or return ``None`` when it cannot read them.

    :py:meth:`~roboto.domain.topics.Topic.get_data_as_df` reads MCAP files through it, so most code never calls it.
    When it returns ``None``, ``McapTopicReader.get_data_as_df`` reads the files message by message instead.

    The frame has one row per log time, as message-by-message reading has: the files' messages are merged by log time,
    and the k-th message at a log time in one file joins the k-th message at that log time in another. Its columns are:

    - One per selected field that is a scalar or an array, named by its dot-delimited path. A selected struct
      contributes a column per scalar or array field inside it, and a ROS 2 time's ``nanosec`` field is found under
      ``nsec`` too.
    - In the order of the message schema, nested fields in place of their struct. When the files store different parts
      of a message, a field one file adds goes beside the other fields of its struct.
    - Of the dtype pyarrow's ``Table.to_pandas`` gives the field's recorded type: integers and floats keep their
      width (``uint8``, ``int16``, ``float32``...), booleans are ``bool``, and strings pandas' string dtype. An
      integer column that holds a null becomes ``float64`` with ``NaN``, and a boolean one ``object`` with ``None``.
    - An array field gives one numpy array per cell: a view of the decoded data for numbers, of dtype ``object``
      holding dicts for structs, ``str`` for strings and arrays for nested arrays.
    - A field missing from a row, such as an unset protobuf message field, an absent IDL ``@optional`` member, or a
      field of a file that has no message at that log time, is ``NaN`` or ``None`` there. A selected field the
      schema has but no message in the range carries is a column of nulls. A selected path the schema lacks is
      left out.

    When several files select the same field, a row takes it from the last of them in ``mappings`` whose message at
    that row's log time carries it.

    Returns ``None`` before downloading any message data when pandas or PyArrow is not installed, ``mappings`` is
    empty, a mapping's representation does not belong to a file, the codec cannot open a file (it has no chunk index,
    more than one channel, or a schema the codec does not decode), or a file's message encoding is JSON or
    MessagePack. Returns ``None`` after downloading when the codec fails to decode a message, or when two files store
    one selected field with different types. The readers ``open_reader`` returned keep their connections and the bytes
    of each file's summary, but not the chunks: a reader drops each chunk's bytes once reads move past it, so a second
    pass downloads the chunks again.

    Each file's chunks download in parallel, ahead of the codec's reads and in the order it reads them, holding a
    bounded number of their bytes at a time; the files are read one after another.

    Args:
        mappings: Message paths to read, each paired with the representation whose MCAP file stores them.
        open_reader: Returns the reader of a mapping's file, given the mapping's position and file ID.
        start_time: Inclusive start of the log-time range, in nanoseconds. ``None`` leaves it unbounded below.
        end_time: Exclusive end of the log-time range, in nanoseconds. ``None`` leaves it unbounded above.

    Raises:
        roboto.storage.SignedUrlExpiredError: A file's URL expires and no fresh URL works.
        OSError: A download fails.
    """
    if (
        import_optional_dependency("pandas", "analytics", errors="ignore") is None
        or import_optional_dependency("pyarrow", "analytics", errors="ignore") is None
    ):
        return None
    if not mappings:
        return None
    if any(mapping.representation.association.association_type != AssociationType.File for mapping in mappings):
        return None

    cursors: list[tuple[str, "mcap_codec.McapCursor", HttpRangeReader]] = []
    try:
        # Open every file before downloading any chunk, so that a file read_frame cannot read costs no chunk.
        for index, mapping in enumerate(mappings):
            cursors.append(_open_cursor(index, mapping, open_reader, start_time, end_time))
        return _frame([_read_rows(file_id, cursor, http_reader) for file_id, cursor, http_reader in cursors])
    except _Unsupported as exc:
        logger.debug("Reading topic data message by message: %s", exc)
        return None
    finally:
        for _, cursor, _ in cursors:
            cursor.close()


def _open_cursor(
    index: int,
    mapping: MessagePathRepresentationMapping,
    open_reader: OpenReader,
    start_time: typing.Optional[int],
    end_time: typing.Optional[int],
) -> tuple[str, "mcap_codec.McapCursor", HttpRangeReader]:
    """Open a cursor over the mapping's file that reads its selected fields in the log-time range."""
    import mcap_codec

    file_id = mapping.representation.association.association_id
    http_reader = open_reader(index, file_id)

    def read_bytes(offset: int, length: int) -> bytes:
        http_reader.seek(offset)
        return http_reader.read(length)

    def open_cursor(projection: "mcap_codec.Projection", threads: int) -> "mcap_codec.McapCursor":
        try:
            return mcap_codec.open_mcap_file(
                read_bytes,
                http_reader.size,
                timestamp=mcap_codec.TimestampSource("message_log_time"),
                projection=projection,
                # The cursor's window includes both ends; end_time is exclusive.
                time_window=(start_time, end_time - 1 if end_time is not None else None)
                if start_time is not None or end_time is not None
                else None,
                decompression_threads=threads,
            )
        except mcap_codec.CodecError as exc:
            raise _Unsupported(f"the codec cannot open file {file_id} ({exc.code}): {exc}") from None

    # Opening reads only the file's summary, which the reader keeps, so the second open downloads nothing.
    with open_cursor(mcap_codec.Projection(include=[]), 0) as probe:
        message_encoding = probe.message_encoding
        channel_schema = probe.channel_schema
    if message_encoding not in _MESSAGE_ENCODINGS:
        raise _Unsupported(f"file {file_id} has message encoding {message_encoding!r}")

    paths = [_resolve(record.path_in_schema, channel_schema) for record in mapping.message_paths]
    include = [list(names) for _, names in sorted({path for path in paths if path is not None})]
    return file_id, open_cursor(mcap_codec.Projection(include=include), mcap_decompression_threads()), http_reader


def _resolve(
    path: collections.abc.Sequence[str], fields: collections.abc.Iterable["pyarrow.Field"]
) -> typing.Optional[tuple[tuple[int, ...], tuple[str, ...]]]:
    """Return the path's position in the schema and its field names, or ``None`` when the schema lacks it.

    The path passes through arrays to the fields of their struct elements, and finds a ROS 2 time's ``nanosec`` field
    under ``nsec``.
    """
    pa = import_optional_dependency("pyarrow", "analytics")

    positions: list[int] = []
    names: list[str] = []
    current: typing.Optional[list["pyarrow.Field"]] = list(fields)
    for component in path:
        if current is None:
            return None
        by_name = {field.name: index for index, field in enumerate(current)}
        if component not in by_name and component == "nsec" and set(by_name) == {"sec", "nanosec"}:
            component = "nanosec"
        if component not in by_name:
            return None
        field = current[by_name[component]]
        positions.append(by_name[component])
        names.append(field.name)
        field_type = field.type
        while (
            pa.types.is_list(field_type)
            or pa.types.is_large_list(field_type)
            or pa.types.is_fixed_size_list(field_type)
        ):
            field_type = field_type.value_type
        current = list(field_type) if pa.types.is_struct(field_type) else None
    return (tuple(positions), tuple(names)) if names else None


def _read_rows(file_id: str, cursor: "mcap_codec.McapCursor", http_reader: HttpRangeReader) -> _FileRows:
    """Stream the chunks the cursor reads into the reader and return the cursor's rows in log-time order."""
    import mcap_codec

    pa = import_optional_dependency("pyarrow", "analytics")
    pc = import_optional_dependency("pyarrow.compute", "analytics")

    # The cursor reads each range of chunk_ranges once and in that order, even with decompression threads, so the
    # stream can release each chunk once the cursor reads the next.
    http_reader.stream_ranges(cursor.chunk_ranges)
    try:
        table = pa.Table.from_batches(list(cursor), schema=cursor.schema)
    except mcap_codec.CodecError as exc:
        raise _Unsupported(f"the codec cannot read file {file_id} ({exc.code}): {exc}") from None
    finally:
        # A new stream ends the previous one: its requests not yet sent are dropped and its threads stop, whether the
        # cursor read every chunk or stopped early.
        http_reader.stream_ranges([])

    # Column 0 is the row number and column 1 the log time, as the codec's read contract fixes them. Rows come in
    # storage order; a stable sort puts them in log-time order and keeps storage order among equal log times.
    log_times = table.column(1)
    if len(log_times) > 1 and pc.any(pc.less(log_times[1:], log_times[:-1])).as_py():
        table = table.take(pc.sort_indices(log_times))
        log_times = table.column(1)
    values = table.drop_columns(table.column_names[:2])
    while any(pa.types.is_struct(field.type) for field in values.schema):
        values = values.flatten()
    return _FileRows(log_times=log_times.to_numpy(), values=values)


def _frame(files: list[_FileRows]) -> tuple[pandas.Series, pandas.DataFrame]:
    """Merge the files' rows by log time into the frame ``read_frame`` returns."""
    np = import_optional_dependency("numpy", "analytics")
    pa = import_optional_dependency("pyarrow", "analytics")
    pc = import_optional_dependency("pyarrow.compute", "analytics")
    pd = import_optional_dependency("pandas", "analytics")

    if len(files) == 1 or all(np.array_equal(file.log_times, files[0].log_times) for file in files[1:]):
        log_times = files[0].log_times
        tables = [file.values for file in files]
    else:
        log_times, rows = _merge_rows([file.log_times for file in files])
        tables = [file.values.take(pa.array(file_rows, mask=file_rows < 0)) for file, file_rows in zip(files, rows)]

    columns: dict[str, typing.Any] = {}
    for name in _column_order(tables):
        column = None
        for table in tables:
            if name not in table.column_names:
                continue
            candidate = table.column(name)
            try:
                # A null is a field the file's message lacks, or a row the file has no message at.
                column = candidate if column is None else pc.coalesce(candidate, column)
            except pa.ArrowException:
                raise _Unsupported(f"the files store column {name!r} with different types") from None
        if column is not None and pa.types.is_integer(column.type) and column.null_count:
            column = column.cast(pa.float64(), safe=False)
        columns[name] = column

    # Without integer_object_nulls, one absent integer inside an array of structs makes pyarrow give that field's
    # integers in every cell as floats, which rounds those beyond 2**53. Integer columns that hold a null are float64
    # by now, so the option leaves them as they are.
    frame = (
        pa.table(columns).to_pandas(split_blocks=True, integer_object_nulls=True)
        if columns
        else pd.DataFrame(index=pd.RangeIndex(len(log_times)))
    )
    return pd.Series(log_times, dtype="int64"), frame


def _merge_rows(file_log_times: list["numpy.ndarray"]) -> tuple["numpy.ndarray", list["numpy.ndarray"]]:
    """Return the merged log times and, per file, the row of that file at each merged row, ``-1`` where it has none.

    A merged row is a log time and an occurrence: the k-th row at a log time in each file joins the k-th row at that
    log time in every other.
    """
    np = import_optional_dependency("numpy", "analytics")

    occurrences = []
    for log_times in file_log_times:
        positions = np.arange(len(log_times))
        run_starts = np.maximum.accumulate(np.where(np.r_[True, log_times[1:] != log_times[:-1]], positions, 0))
        occurrences.append(positions - run_starts)
    all_times = np.concatenate(file_log_times)
    all_occurrences = np.concatenate(occurrences)
    order = np.lexsort((all_occurrences, all_times))
    sorted_times = all_times[order]
    sorted_occurrences = all_occurrences[order]
    new_row = np.r_[True, (sorted_times[1:] != sorted_times[:-1]) | (sorted_occurrences[1:] != sorted_occurrences[:-1])]
    merged_row = np.empty(len(order), dtype="int64")
    merged_row[order] = np.cumsum(new_row) - 1

    rows = []
    offset = 0
    for log_times in file_log_times:
        file_rows = np.full(int(new_row.sum()), -1, dtype="int64")
        file_rows[merged_row[offset : offset + len(log_times)]] = np.arange(len(log_times))
        rows.append(file_rows)
        offset += len(log_times)
    return sorted_times[new_row], rows


def _column_order(tables: list["pyarrow.Table"]) -> list[str]:
    """Return the tables' column names, each table's in its own order, a name another table adds beside its struct.

    Every column of the first table keeps its place, and a column of a later table goes after the last column that
    shares the longest dot-delimited prefix with it.
    """
    tree: dict[str, typing.Any] = {}
    for table in tables:
        for name in table.column_names:
            node = tree
            for component in name.split("."):
                node = node.setdefault(component, {})
            node[""] = name

    names: list[str] = []

    def walk(node: dict[str, typing.Any]) -> None:
        for key, child in node.items():
            if key == "":
                names.append(child)
            else:
                walk(child)

    walk(tree)
    return names
