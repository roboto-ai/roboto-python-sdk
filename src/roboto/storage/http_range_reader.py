# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import bisect
import collections.abc
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import datetime
import logging
import os
import re
import threading
import typing
import urllib.parse
import weakref

import urllib3

from ..http.tls import https_ssl_context
from ..warnings import experimental
from ._retry_after import RETRY_AFTER_STATUSES, RetryAfterWaits
from .sparse_buffer import SparseBuffer

logger = logging.getLogger(__name__)


_READ_AHEAD_SIZE = 8 * 1024 * 1024
"""Default number of bytes a read fetches from its position when the cache lacks them.

A large value keeps the request count low when reading consecutive data, at the cost of fetching bytes past the end
of a small read; the latency of each request costs more than the extra bytes for most reads.
"""

_SMALL_FILE_THRESHOLD = 2 * 1024 * 1024
"""Number of bytes at or below which the reader fetches the whole file when it opens.

An MCAP reader reads the footer, then the summary, then the data, so a small file read range by range costs more
requests than fetching it whole.
"""

_GAP_COALESCE_THRESHOLD = 64 * 1024
"""Number of bytes at or below which a fetch extends across the gap between it and a cached range.

Fetching the gap with the read joins the new bytes to the cached range, so a later read of the gap needs no request
of its own.
"""

_MAGIC_CHECK_THRESHOLD = 64
"""Number of bytes at or below which a read at offset 0 fetches only the bytes it asks for.

Such a read is a check of the file's magic bytes, as ``mcap.reader.SeekingReader`` makes on its first 8 bytes, so
read-ahead would fetch data the caller may never read.
"""

_FOOTER_READ_BEHIND_SIZE = 128 * 1024
"""Number of bytes at the end of the file that the reader fetches together, in one request.

An MCAP file keeps its summary and footer there, and a reader reads both before any data, so one request serves
them.
"""


def _is_running_in_aws() -> bool:
    """Return whether the process runs on Amazon ECS or AWS Lambda, judged by environment variables they set."""

    if os.environ.get("ECS_CONTAINER_METADATA_URI"):
        return True
    if os.environ.get("ECS_CONTAINER_METADATA_URI_V4"):
        return True

    if os.environ.get("AWS_EXECUTION_ENV"):
        return True

    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return True

    return False


def _get_min_bytes_per_thread() -> int:
    """Return how many bytes of a prefetch range justify one more parallel connection.

    Each connection pays for a TCP handshake, TLS negotiation and TCP slow start. On a slow link, parallel
    connections make up for slow start, so the threshold is 1 MiB. On Amazon ECS or AWS Lambda the network is fast
    enough that the setup of more connections usually costs more than it saves, so the threshold is 100 MiB.
    """
    if _is_running_in_aws():
        return 100 * 1024 * 1024
    else:
        return 1024 * 1024


_MIN_BYTES_PER_THREAD = _get_min_bytes_per_thread()


_MAX_PREFETCH_THREADS = 32
"""Maximum number of connections the process's readers hold to one host, and of parallel requests in one prefetch.

Range requests spend their time waiting on the network, not the CPU, so the limit does not scale with the core
count; 32 is the cap ``concurrent.futures.ThreadPoolExecutor`` puts on its default worker count.
``_MIN_BYTES_PER_THREAD`` keeps a small prefetch from using that many.
"""


_STREAM_MAX_REQUESTS_IN_FLIGHT = 8
"""Number of requests ``HttpRangeReader.stream_ranges`` keeps in flight at most when its caller sets no limit."""

_STREAM_MAX_BUFFERED_BYTES = 32 * 1024 * 1024
"""Number of bytes of ranges ``HttpRangeReader.stream_ranges`` holds at most when its caller sets no bound."""

_BODY_READ_RETRIES = 3
"""Number of times a range request whose response body breaks off or stalls is sent again."""

_BODY_BREAKS = (
    urllib3.exceptions.ProtocolError,
    urllib3.exceptions.ReadTimeoutError,
    urllib3.exceptions.SSLError,
)
"""Errors urllib3 raises when a response body breaks off: the connection drops, the body stalls, or a TLS record fails
(a bad record MAC or a decryption failure), after which the range is requested again."""

_TIMEOUT = urllib3.Timeout(connect=10.0, read=30.0)
"""Seconds a request waits to connect, and then for each next part of the response, before it fails as stalled.

The read timeout bounds the wait between two reads from the socket, not the whole response, so a large range that
arrives slowly but steadily never reaches it. S3 sends a response's first byte in about 100 to 200 ms, so 30 s without
a byte means the connection stalled. A request that times out is sent again, as other network errors are.
"""

_RETRIED_SERVER_ERROR_STATUSES = frozenset({500, 502, 503, 504})
"""HTTP statuses after which a request is sent again up to 3 times: S3 answers 500 for an internal error and 503 when it
is busy or asks for fewer requests (``SlowDown``), and a proxy on the way answers 502 or 504.

A 413, 429 or 503 with a ``Retry-After`` header is left to ``RetryAfterWaits`` instead.
"""


class _Retry(urllib3.Retry):
    """``urllib3.Retry`` that returns an answer ``RetryAfterWaits`` waits for, rather than sending the request again
    before the time the server asked for."""

    def is_retry(self, method: str, status_code: int, has_retry_after: bool = False) -> bool:
        if has_retry_after and status_code in RETRY_AFTER_STATUSES:
            return False
        return super().is_retry(method, status_code, has_retry_after)


# The type stubs in use describe urllib3 1.26, which lacks backoff_jitter and backoff_max.
_RETRY = _Retry(  # type: ignore[call-arg]
    total=6,
    connect=3,
    read=3,
    status=3,
    other=3,
    status_forcelist=_RETRIED_SERVER_ERROR_STATUSES,
    backoff_factor=0.5,
    backoff_jitter=0.5,
    backoff_max=8,
    raise_on_status=False,
    respect_retry_after_header=False,
)
"""Retries of each request: up to 3 after connection errors, 3 after read errors and 3 after a status in
``_RETRIED_SERVER_ERROR_STATUSES``, and no more than 6 in all.

The first retry is sent at once. Each later one waits twice as long as the one before, starting at 1 s, plus up to 0.5 s
at random so that readers whose requests fail together do not retry together; no wait exceeds 8 s. When the last answer
still has one of those statuses the response is returned, not raised, so ``_raise_for_status`` raises
``HttpServerError`` with its status.
"""


_CLOCK_SKEW = datetime.timedelta(seconds=60)
"""Margin by which the local clock may lag the server's, when the reader judges from a URL's expiry time that it
expired."""


class SignedUrlExpiredError(OSError):
    """The signed URL a range reader reads was refused because it, or the credentials that signed it, expired.

    :py:class:`~roboto.storage.HttpRangeReader` raises it from its constructor, ``read`` and ``prefetch_range``, and
    :py:func:`~roboto.formats.mcap.open_for_window` lets it through. A reader given a ``url_refresher`` raises it only
    when the fresh URL is refused too. It is an ``OSError``, so code that catches ``OSError`` also catches it.
    """

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status
        """HTTP status of the refusal: 403 for an expired URL, 400 for expired signing credentials."""

    def __reduce__(self) -> tuple[type[SignedUrlExpiredError], tuple[str, int]]:
        """Return the constructor arguments pickle rebuilds the error from, so it can cross between processes."""
        return type(self), (str(self), self.status)


class HttpServerError(OSError):
    """The server answered a range request with an HTTP 5xx status, and still did after the reader's retries.

    :py:class:`~roboto.storage.HttpRangeReader` raises it from its constructor, ``read`` and ``prefetch_range``. A
    request answered 500, 502, 503 or 504 is first sent again up to 3 times, waiting longer each time; another 5xx
    status raises at once. The status reports a failure of the server or of a proxy on the way, not a fault of the file
    or the request, so a caller can retry later or stop rather than treat the file as unreadable. It is an
    ``OSError``, so code that catches ``OSError`` also catches it.
    """

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status
        """HTTP status of the server's last answer, from 500 to 599."""

    def __reduce__(self) -> tuple[type[HttpServerError], tuple[str, int]]:
        """Return the constructor arguments pickle rebuilds the error from, so it can cross between processes."""
        return type(self), (str(self), self.status)


@dataclasses.dataclass(frozen=True)
class _Endpoint:
    """URL a reader sends its requests to, with the pool of connections to the URL's host."""

    url: str

    path: str
    """Path of the URL with its query string, which holds a signed URL's signature."""

    pool: _Pool

    def request(self, range_header: str, preload_content: bool) -> typing.Any:
        """Send a GET request with this ``Range`` header and return its response, whatever its status.

        ``urllib3`` names the request's path and query string in the ``MaxRetryError`` it raises when its retries are
        spent, so that error is raised again naming the path alone. What urllib3 logs meanwhile names the path alone
        too (``_QueryStringFilter``).
        """
        sending = _SENDING.set(True)
        try:
            return self.pool.request("GET", self.path, headers={"Range": range_header}, preload_content=preload_content)
        except urllib3.exceptions.MaxRetryError as error:
            raise self.retries_spent(error.reason) from None
        finally:
            _SENDING.reset(sending)

    def retries_spent(self, reason: typing.Optional[Exception]) -> urllib3.exceptions.MaxRetryError:
        """Build the ``MaxRetryError`` for a request whose retries ended in ``reason``, naming the path alone."""
        return urllib3.exceptions.MaxRetryError(self.pool, urllib.parse.urlsplit(self.path).path, reason)


def _s3_error_field(body: bytes, name: str) -> typing.Optional[str]:
    """Return the text of the ``<name>`` element of an S3 XML error body, or ``None`` when the body has none."""
    match = re.search(rb"<%s>([^<]*)</%s>" % (name.encode(), name.encode()), body)
    return match.group(1).decode(errors="replace") if match else None


def _url_has_expired(url: str) -> bool:
    """Return whether the signed URL's ``X-Amz-Date`` plus ``X-Amz-Expires`` has passed, allowing for clock skew.

    A URL without both parameters, or with a value that does not parse, has not expired by this test.
    """
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    try:
        signed_at = datetime.datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ")
        lifetime = datetime.timedelta(seconds=int(query["X-Amz-Expires"][0]))
    except (KeyError, ValueError):
        return False
    expires_at = signed_at.replace(tzinfo=datetime.timezone.utc) + lifetime
    return datetime.datetime.now(datetime.timezone.utc) + _CLOCK_SKEW >= expires_at


def _is_expired_refusal(resp: typing.Any, url: str) -> bool:
    """Return whether the response refuses ``url`` because it, or the credentials that signed it, expired.

    S3 answers an expired URL with 403 and the error code ``AccessDenied``, message "Request has expired", and a URL
    signed by credentials that expired first with 400 and the code ``ExpiredToken``. A 403 from a server that sends
    another body counts too when the URL's own expiry time has passed.
    """
    status = getattr(resp, "status", None)
    if status not in (400, 403):
        return False
    body = getattr(resp, "data", None) or b""
    if status == 400:
        return _s3_error_field(body, "Code") == "ExpiredToken"
    return _url_has_expired(url) or (
        _s3_error_field(body, "Code") == "AccessDenied" and _s3_error_field(body, "Message") == "Request has expired"
    )


def _release(resp: typing.Any) -> None:
    """Return the connection of a response to its pool, closing it first in case the body was not read to its end.

    ``urllib3`` returns the connection of a body read to its end by itself, and closing the response then does
    nothing. A connection closed here is opened again by the request that takes it next.
    """
    resp.close()
    resp.release_conn()


def _read_body(resp: typing.Any, length: int) -> bytes:
    """Return the next ``length`` bytes of the body of ``resp``, fewer only when the body ends first.

    ``urllib3`` may return fewer bytes than asked before the body ends, and returns no bytes only at its end, so the
    reads repeat until one returns none. When the first read returns them all, its ``bytes`` is returned as it is.
    """
    parts = [resp.read(length)]
    received = len(parts[0])
    while received < length and parts[-1]:
        parts.append(resp.read(length - received))
        received += len(parts[-1])
    return parts[0] if len(parts) == 1 else b"".join(parts)


_SENDING: contextvars.ContextVar[bool] = contextvars.ContextVar("roboto_http_range_reader_sending", default=False)
"""Whether the current thread is sending a reader's request, retries included, so that ``_QueryStringFilter`` acts."""

_URLLIB3_LOGGERS_NAMING_URLS = ("urllib3.connectionpool", "urllib3.connection", "urllib3.util.retry")
"""Names of the urllib3 loggers whose records name a request's path and query string, such as its retry warnings."""

_QUERY_STRING = re.compile(r"\?[^\s'\"]*")


class _QueryStringFilter(logging.Filter):
    """Logging filter that removes query strings from the records urllib3 logs while it sends a reader's request.

    A signed URL's signature works as a credential, so it reaches no log. Records of requests other code sends are left
    as they are.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if _SENDING.get():
            record.msg = _QUERY_STRING.sub("", record.getMessage())
            record.args = None
            if record.exc_info:
                record.exc_text = _QUERY_STRING.sub("", logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
        return True


for _name in _URLLIB3_LOGGERS_NAMING_URLS:
    logging.getLogger(_name).addFilter(_QueryStringFilter())


def _url_for_messages(url: str) -> str:
    """Return the scheme, host and path of ``url``, leaving out the query string that holds a signed URL's signature.

    Error messages name a URL this way. The fragment and any user name and password are left out too.
    """
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc.rpartition("@")[2], parsed.path, "", ""))


_MAX_UNUSED_HOSTS = 8
"""How many hosts' connections the process keeps while no reader is open on them."""

_Pool = urllib3.HTTPConnectionPool | urllib3.HTTPSConnectionPool


@dataclasses.dataclass
class _HostPool:
    """One host's pool in :py:class:`_HostPools`, with how many open readers use it."""

    pool: _Pool
    made_by: type
    """The urllib3 class the pool was made by."""
    readers: int = 0


class _HostPools:
    """The connection pools of every open :py:class:`HttpRangeReader` in the process, one per scheme and host.

    Readers of files on one host share that host's pool, so a reader opened after another was closed sends its
    requests on the connections that the earlier one left open. A server that checks each new connection then checks a
    few connections per process rather than a few per file. A host's pool outlives its last reader, unless urllib3's
    pool class has been replaced since the pool was made, as a test that patches the class does: the next reader then
    gets a pool of the class in place. Once more than :py:data:`_MAX_UNUSED_HOSTS` pools have no reader, the pool that
    has had none for longest is closed.
    """

    def __init__(self) -> None:
        self.__lock = threading.Lock()
        # Insertion order is the order of last use: a pool is moved to the end whenever a reader takes it.
        self.__hosts: dict[tuple[str, str], _HostPool] = {}

    def take(self, scheme: str, host: str) -> _Pool:
        """Return the pool for ``scheme`` and ``host``, making it if there is none, and count one more reader on it.

        The caller passes the pool to :py:meth:`give_back`, once, when it will send no more requests.
        """
        key = (scheme, host)
        made_by: type = urllib3.HTTPSConnectionPool if scheme == "https" else urllib3.HTTPConnectionPool
        replaced: _Pool | None = None
        with self.__lock:
            entry = self.__hosts.pop(key, None)
            if entry is not None and entry.made_by is not made_by:
                # urllib3's pool class was replaced since this pool was made, as a test that patches it does. The
                # pool is not what a reader opened now would get, so it is dropped: closed here if no reader is
                # open on it, else left to its readers, whose giving it back no longer counts.
                if entry.readers == 0:
                    replaced = entry.pool
                entry = None
            if entry is None:
                # With block=True, a request waits for a free connection rather than opening more than
                # _MAX_PREFETCH_THREADS.
                tls: dict[str, typing.Any] = {"ssl_context": https_ssl_context()} if scheme == "https" else {}
                pool = made_by(host, maxsize=_MAX_PREFETCH_THREADS, block=True, timeout=_TIMEOUT, retries=_RETRY, **tls)
                entry = _HostPool(pool=pool, made_by=made_by)
            entry.readers += 1
            self.__hosts[key] = entry
        if replaced is not None:
            replaced.close()
        return entry.pool

    def give_back(self, pool: _Pool, scheme: str, host: str, *, discard: bool = False) -> None:
        """Count one reader fewer on ``pool``, which :py:meth:`take` returned for ``scheme`` and ``host``.

        Does nothing when ``pool`` is not the pool held for ``scheme`` and ``host``, as when a forked child closes
        a reader that its parent opened: the reader was never counted in the child, and the child's readers of that
        host use another pool.

        Args:
            pool: Pool that :py:meth:`take` returned.
            scheme: Scheme the pool was taken for.
            host: Host the pool was taken for.
            discard: Whether to close the pool if this was its last reader, rather than keep its connections for
                the next one. A reader whose opening requests failed sets it, since the connections may be at fault.
        """
        key = (scheme, host)
        closing: list[_Pool] = []
        with self.__lock:
            entry = self.__hosts.get(key)
            if entry is None or entry.pool is not pool:
                return
            entry.readers -= 1
            if entry.readers > 0:
                return
            unused = [k for k, e in self.__hosts.items() if e.readers == 0]
            dropped = unused[: max(0, len(unused) - _MAX_UNUSED_HOSTS)]
            if discard and key not in dropped:
                dropped.append(key)
            for k in dropped:
                closing.append(self.__hosts.pop(k).pool)
        for unused_pool in closing:
            unused_pool.close()

    def forget(self) -> None:
        """Drop every pool without closing it, so that the next reader of each host makes a new one.

        A forked child calls this: its copies of the parent's sockets must not carry its requests, and closing
        them is left to the readers and the parent that still use them. The lock is replaced too, since a thread
        that does not exist in the child may have held it when the parent forked.
        """
        self.__lock = threading.Lock()
        self.__hosts = {}


_HOST_POOLS = _HostPools()


def _forget_pools_after_fork() -> None:
    _HOST_POOLS.forget()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_pools_after_fork)


@contextlib.contextmanager
def _stop_waits_on_error() -> collections.abc.Iterator[threading.Event]:
    """Yield an event that ends the ``Retry-After`` waits of requests it is passed to, and set it if the block raises.

    Enter it after a ``ThreadPoolExecutor`` in the same ``with`` statement, so that it is set before the executor
    waits for its threads. A request that fails, or Ctrl-C, then ends the other requests' waits rather than holding
    the caller for up to 15 minutes while they wait to be sent again.
    """
    stop = threading.Event()
    try:
        yield stop
    except BaseException:
        stop.set()
        raise


def _raise_for_status(resp: typing.Any, what: str, url: str) -> None:
    """Reject a range request's response whose status is not 200 or 206, by raising ``OSError``.

    A server answers a range request with 206 (Partial Content), or with 200 and the whole file when it ignores the
    ``Range`` header. Any other status comes with an error payload, which must never be stored as file bytes. A
    refusal of an expired URL raises ``SignedUrlExpiredError``, and a 5xx status ``HttpServerError``.
    """
    status = getattr(resp, "status", None)
    if status is not None and status not in (200, 206):
        answer = f"HTTP {status} from {what}"
        location = f"URL: {_url_for_messages(url)}"
        if _is_expired_refusal(resp, url):
            raise SignedUrlExpiredError(
                f"{answer}: the signed URL, or the credentials that signed it, expired. {location}", status=status
            )
        if 500 <= status <= 599:
            raise HttpServerError(f"{answer}: the server failed to answer the request. {location}", status=status)
        raise OSError(f"{answer}: the server refused the request. {location}")


@dataclasses.dataclass
class _StreamedRequest:
    """Request for one or more ranges ``HttpRangeReader.stream_ranges`` was given, with its outcome once it ends."""

    offset: int
    length: int
    done: bool = False
    data: typing.Optional[bytes] = None
    error: typing.Optional[BaseException] = None


class _RangeStream:
    """Downloads of a list of ranges, ahead of reads that take them in list order, for ``HttpRangeReader``.

    Consecutive ranges in the list share one request when each starts at most ``_GAP_COALESCE_THRESHOLD`` bytes after
    the previous one ends and the request spans at most ``_READ_AHEAD_SIZE`` bytes; the bytes between them are
    downloaded with them. Requests start in list order on the stream's threads, at most ``max_requests_in_flight`` at
    a time, while the lengths of the requests started and not released add up to at most ``max_buffered_bytes``; with
    nothing held, the next request starts whatever its length. A read that starts in a range releases every request
    before the one holding that range.
    """

    def __init__(
        self,
        ranges: collections.abc.Sequence[tuple[int, int]],
        fetch: typing.Callable[[int, int, threading.Event], bytes],
        max_requests_in_flight: int,
        max_buffered_bytes: int,
    ):
        self.__executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_requests_in_flight, thread_name_prefix="HttpRangeReader"
        )
        self.__requests: list[_StreamedRequest] = []
        # (offset, end, index of its request) of each range, sorted by offset, so a read finds the range holding its
        # position by bisection.
        located: list[tuple[int, int, int]] = []
        for offset, length in ranges:
            previous = self.__requests[-1] if self.__requests else None
            if (
                previous is not None
                and 0 <= offset - (previous.offset + previous.length) <= _GAP_COALESCE_THRESHOLD
                and offset + length - previous.offset <= _READ_AHEAD_SIZE
            ):
                previous.length = offset + length - previous.offset
            else:
                self.__requests.append(_StreamedRequest(offset, length))
            located.append((offset, offset + length, len(self.__requests) - 1))
        located.sort()
        self.__offsets = [offset for offset, _, _ in located]
        self.__located = located
        self.__fetch = fetch
        # Set on close, to end the Retry-After waits of the requests in flight.
        self.__stop = threading.Event()
        self.__max_requests_in_flight = max_requests_in_flight
        self.__max_buffered_bytes = max_buffered_bytes

        # Guards the fields below and each request's done, data and error; notified when a request ends or on close.
        self.__changed = threading.Condition()
        # Index of the first request not released.
        self.__first_held = 0
        self.__next_to_start = 0
        self.__in_flight = 0
        # Sum of the lengths of the requests started and not released, whether in flight or done.
        self.__held_bytes = 0
        self.__closed = False

        with self.__changed:
            self.__start_requests()

    def read(self, pos: int, size: int) -> typing.Optional[bytes]:
        """Return up to ``size`` bytes at ``pos`` from the request of the range holding ``pos``, once it ends.

        Returns ``None`` when no range holds ``pos``, when its request was released, or when the stream is closed.
        Raises the exception of the request when the request failed.
        """
        position = bisect.bisect_right(self.__offsets, pos) - 1
        if position < 0:
            return None
        _, end, index = self.__located[position]
        if pos >= end:
            return None
        streamed = self.__requests[index]

        with self.__changed:
            if index < self.__first_held:
                return None
            if index > self.__first_held:
                self.__release_before(index)
            while not streamed.done and not self.__closed:
                self.__changed.wait()
            if streamed.error is not None:
                raise streamed.error
            data = streamed.data

        if data is None:
            return None
        start = pos - streamed.offset
        return data[start : start + size]

    def close(self) -> None:
        """Cancel the requests not started, wait for those in flight, and drop every request's bytes.

        A request in flight that is waiting because the server asked it to is not sent again.
        """
        self.__stop.set()
        with self.__changed:
            self.__closed = True
            self.__changed.notify_all()
        self.__executor.shutdown(wait=True, cancel_futures=True)
        with self.__changed:
            self.__requests = []
            self.__located = []
            self.__offsets = []

    def __download(self, index: int) -> None:
        """Send the request at ``index``, keep its bytes or its exception, and start the requests that then fit."""
        streamed = self.__requests[index]
        data: typing.Optional[bytes] = None
        error: typing.Optional[BaseException] = None
        # Any exception is kept, so the read waiting for this request wakes and raises it.
        try:
            data = self.__fetch(streamed.offset, streamed.length, self.__stop)
        except BaseException as exc:
            error = exc

        with self.__changed:
            self.__in_flight -= 1
            if index < self.__first_held:
                self.__held_bytes -= streamed.length
            else:
                streamed.data = data
                streamed.error = error
                streamed.done = True
            self.__start_requests()
            self.__changed.notify_all()

    def __release_before(self, index: int) -> None:
        """Release the held requests before ``index``, skip those never started, and start the requests that fit.

        A released request still in flight gives back its length when it ends. Call with the lock held.
        """
        for released in self.__requests[self.__first_held : min(index, self.__next_to_start)]:
            if released.done:
                self.__held_bytes -= released.length
                released.data = None
                released.error = None
        self.__first_held = index
        self.__next_to_start = max(self.__next_to_start, index)
        self.__start_requests()

    def __start_requests(self) -> None:
        """Start the next requests, in list order, while the limit and the bound allow. Call with the lock held."""
        while (
            not self.__closed
            and self.__next_to_start < len(self.__requests)
            and self.__in_flight < self.__max_requests_in_flight
        ):
            streamed = self.__requests[self.__next_to_start]
            if self.__held_bytes > 0 and self.__held_bytes + streamed.length > self.__max_buffered_bytes:
                return
            self.__held_bytes += streamed.length
            self.__in_flight += 1
            self.__executor.submit(self.__download, self.__next_to_start)
            self.__next_to_start += 1


class HttpRangeReader:
    """A seekable, read-only file-like object over a file at an HTTP URL, which fetches only the bytes it reads.

    It implements the methods of ``typing.IO[bytes]`` that ``mcap.reader`` calls, such as ``read``, ``seek`` and
    ``tell``; ``as_io_bytes`` types it as ``typing.IO[bytes]``.

    Constructing the reader requests the file's first 8 bytes and its last 128 KiB at the same time, and takes the
    file's size from the first response. A file of at most 2 MiB is then fetched whole.

    Reads come from an in-memory cache that keeps every byte fetched, so reading the same bytes again makes no
    request. A read the cache cannot serve fetches ``read_ahead_size`` bytes from its position, or the whole of the
    file's last 128 KiB when it starts there. A fetch leaves out cached bytes at either end, and extends across a gap
    of at most 64 KiB to a neighboring cached range. ``prefetch_range`` fetches a known range ahead of reads, over
    parallel connections. ``stream_ranges`` downloads a list of ranges ahead of the reads that take them, in parallel
    and within a memory bound, and keeps their bytes outside the cache only until reads move past them.

    All readers in the process share one pool of at most 32 connections to each host, and a closed reader leaves
    its connections open for the next reader of that host. A request waits while all 32 are in use, whichever
    readers use them.

    A request fails as stalled when connecting takes over 10 s or when no byte of its response arrives for 30 s; a
    slow response that keeps arriving does not fail. Each request is sent again up to 3 times after a connection
    error, up to 3 times after a read error or a stall before the response's status, and up to 3 times after an HTTP
    status of 500, 502, 503 or 504, but no more than 6 times in all. A request that the server answers 413, 429 or 503
    with a ``Retry-After`` header is instead sent again after the time in the header, for up to 15 minutes from the
    first such answer. A request of ``read``, ``prefetch_range`` or ``stream_ranges`` whose response body breaks off,
    stalls or meets a TLS error is sent again for the whole range, up to 3 times.

    When the server refuses a request because the URL, or the credentials that signed it, expired, a reader given a
    ``url_refresher`` calls it for a fresh URL, sends the refused request once more to that URL, and sends every later
    request there too. Requests refused at the same time share one call. The reader takes a fresh URL each time its
    URL expires, but sends each request at most twice.

    Args:
        url: URL of the file, such as a signed download URL. The server must answer HTTP ``Range`` requests.
        read_ahead_size: Number of bytes a read fetches from its position when the cache lacks them, unless the read
            asks for more. Defaults to 8 MiB.
        url_refresher: Function called with no arguments when the server refuses the URL as expired, which returns
            a fresh URL of the same file. ``None`` raises :py:class:`~roboto.storage.SignedUrlExpiredError` at the
            first such refusal.

    Raises:
        SignedUrlExpiredError: The server refuses a request because the URL, or the credentials that signed it,
            expired, and the reader has no ``url_refresher`` or the server refuses the fresh URL too. Later reads and
            prefetches raise it the same way.
        HttpServerError: The server answers a request with an HTTP 5xx status, and still does after 3 retries for
            500, 502, 503 and 504. A 503 with a ``Retry-After`` header raises it only once the server has asked the
            request to wait for 15 minutes. Later reads and prefetches raise it the same way.
        OSError: The server answers either opening request with a status other than 200 or 206, sends no
            ``Content-Range`` header with the file's size, or, for a file of at most 2 MiB, returns a last-128-KiB
            response that stops short of the end of the file. Later reads and prefetches raise ``OSError`` when a
            response has an HTTP error status, holds bytes other than the ones requested, ends before the last of
            them, or gives a file size other than the one learnt when the reader opened, as when a fresh URL names
            another file.
        urllib3.exceptions.MaxRetryError: An opening request still fails with a network error or stalls after 3
            retries. Later reads and prefetches raise it the same way, and also when a response body still breaks off
            or stalls after 3 retries. Its ``reason`` is the last error, such as ``urllib3.exceptions.ProtocolError``
            or ``urllib3.exceptions.ReadTimeoutError``.
    """

    def __init__(
        self,
        url: str,
        read_ahead_size: int = _READ_AHEAD_SIZE,
        url_refresher: typing.Optional[typing.Callable[[], str]] = None,
    ):
        self.__read_ahead_size = read_ahead_size
        self.__url_refresher = url_refresher
        self.__refresh_lock = threading.Lock()
        self.__downloaded_bytes = 0
        self.__downloaded_bytes_lock = threading.Lock()
        self.__pos = 0
        self.__stream: typing.Optional[_RangeStream] = None
        # The pool of each (scheme, host) the reader has sent requests to, with the call that gives it back once: at
        # close() or when the reader is collected without being closed, so that a reader its caller drops does not
        # keep its hosts' connections open for the life of the process.
        self.__pools: dict[tuple[str, str], tuple[_Pool, weakref.finalize]] = {}
        self.__endpoint = self.__endpoint_for(url)

        # A caller whose constructor call raised has no reader to close, so give the pools back on any exception
        # from the opening requests, then re-raise it.
        try:
            self.__open()
        except BaseException:
            for (scheme, host), (pool, give_back) in self.__pools.items():
                give_back.detach()
                _HOST_POOLS.give_back(pool, scheme, host, discard=True)
            raise

    def __enter__(self) -> "HttpRangeReader":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def size(self) -> int:
        """Size of the file, in bytes."""
        return self.__size

    @property
    def downloaded_bytes(self) -> int:
        """Number of bytes of the file the reader has downloaded, counting its opening requests.

        It counts the bytes of each response the reader accepted, so a byte downloaded twice counts twice, and a
        response that broke off and was requested again counts once. It keeps its value after ``close``.
        """
        return self.__downloaded_bytes

    def close(self) -> None:
        """Release the reader's cached bytes. Its HTTP connections stay open for other readers of the same host.

        The requests of ``stream_ranges`` not yet sent are never sent, and ``close`` returns once those in flight end.
        A reader that is never closed gives its connections back once it is garbage collected.
        """
        if self.__stream is not None:
            self.__stream.close()
        self.__buffer.clear()
        for _, give_back in self.__pools.values():
            give_back()

    def prefetch_range(self, start: int, end: int) -> None:
        """Download the bytes from ``start`` through ``end`` into the cache, over parallel requests.

        Bytes the cache already holds, such as the ones fetched when the reader opened, are not fetched again. The
        rest are fetched in parallel requests of at most 1/N of the whole range each, where N is the number of whole
        MiB in the range, from 1 to 32. On Amazon ECS or AWS Lambda, N counts whole 100 MiB instead, since more
        connections rarely make the transfer faster there.

        Args:
            start: Offset of the first byte to fetch.
            end: Offset of the last byte to fetch. The range includes it.

        Raises:
            SignedUrlExpiredError: The server refuses a request because the URL expired, and the reader cannot take a
                fresh URL that it accepts.
            HttpServerError: A response still has an HTTP 5xx status after the retries the class describes.
            OSError: A response has another HTTP error status, holds bytes other than the ones requested, ends before
                the last of them, or gives another file size.
            urllib3.exceptions.MaxRetryError: A request still fails with a network error, or its response body still
                breaks off or stalls, after 3 retries. Its ``reason`` is the last error.
        """
        # Subtract cached regions from [start, end], leaving uncovered spans.
        spans = [(start, end)]
        for region_start, region_end in self.__buffer.regions:  # region_end is exclusive
            remaining: list[tuple[int, int]] = []
            for span_start, span_end in spans:
                if region_end <= span_start or region_start > span_end:
                    remaining.append((span_start, span_end))
                    continue
                if span_start < region_start:
                    remaining.append((span_start, region_start - 1))
                if span_end >= region_end:
                    remaining.append((region_end, span_end))
            spans = remaining
            if not spans:
                return

        # Size the batches from the whole range, not the uncached bytes, so cached bytes never lower the number of
        # parallel requests below what the uncached range would get.
        total_size = end - start + 1
        num_batches = max(1, min(total_size // _MIN_BYTES_PER_THREAD, _MAX_PREFETCH_THREADS))
        chunk_size = (total_size + num_batches - 1) // num_batches

        batches: list[tuple[int, int]] = []
        for span_start, span_end in spans:
            pos = span_start
            while pos <= span_end:
                batch_end = min(pos + chunk_size - 1, span_end)
                batches.append((pos, batch_end))
                pos = batch_end + 1

        self.__fetch_batches_parallel(batches)

    @experimental
    def stream_ranges(
        self,
        ranges: collections.abc.Sequence[tuple[int, int]],
        *,
        max_requests_in_flight: typing.Optional[int] = None,
        max_buffered_bytes: typing.Optional[int] = None,
    ) -> None:
        """Download ``ranges``, given as ``(offset, length)`` in the order they will be read, ahead of the reads.

        Returns at once; the reader's own threads send the requests. Consecutive ranges in the list share one request
        when each starts at most 64 KiB after the previous one ends and the request spans at most 8 MiB; the bytes
        between them are downloaded too. Requests start in list order, at most ``max_requests_in_flight`` at a time,
        while the lengths of the requests started and not yet released add up to at most ``max_buffered_bytes``. A
        request longer than that bound starts alone, once nothing else is held. A range the cache already holds whole
        is not requested.

        A ``read`` at a position inside a range waits for the range's download and returns its bytes, and a read that
        runs past the end of the range into the next one returns the bytes of both. A read that starts in a range
        releases every range listed before it, except those that share its request: their bytes are dropped, and those
        not yet requested never are. A read outside every range, or in a released range, is served from the cache or a
        request of its own, as it would be without this call, so reading out of order returns the right bytes, only
        more slowly.

        A failed request raises nothing here. The read that reaches one of its ranges raises the request's exception,
        after the ranges of the requests before it are read intact. A request refused because the URL expired is first
        sent again to a fresh URL, as the class describes. ``close`` cancels the requests not yet sent, waits for those
        in flight, and drops the bytes of every range. As without this call, reads must come from one thread at a time.

        A later call ends the stream of the previous one as ``close`` does, before it starts its own: the previous
        stream's requests not yet sent are never sent, the call returns once those in flight end, and their bytes are
        dropped. The reader stays open, so its cache and connections serve the new stream, and reading the file again
        sends no opening requests.

        Args:
            ranges: Byte ranges of the file, each ``(offset, length)``, in the order reads will take them.
            max_requests_in_flight: Maximum number of requests in flight at once. ``None`` uses 8.
            max_buffered_bytes: Maximum sum of the lengths of the requests started and not yet released. ``None`` uses
                32 MiB.

        Raises:
            ValueError: ``max_requests_in_flight`` is less than 1.
        """
        if self.__stream is not None:
            self.__stream.close()
            self.__stream = None
        regions = self.__buffer.regions
        self.__stream = _RangeStream(
            [
                (offset, length)
                for offset, length in ranges
                if not any(start <= offset and offset + length <= end for start, end in regions)
            ],
            self.__fetch,
            _STREAM_MAX_REQUESTS_IN_FLIGHT if max_requests_in_flight is None else max_requests_in_flight,
            _STREAM_MAX_BUFFERED_BYTES if max_buffered_bytes is None else max_buffered_bytes,
        )

    def read(self, size: int = -1) -> bytes:
        if self.__pos >= self.__size:
            return b""
        if size < 0:
            size = self.__size - self.__pos

        size = min(size, self.__size - self.__pos)

        parts: list[bytes] = []
        while self.__stream is not None and size > 0:
            part = self.__stream.read(self.__pos, size)
            if part is None:
                break
            parts.append(part)
            self.__pos += len(part)
            size -= len(part)
        if size > 0:
            parts.append(self.__read_through_cache(size))
        return b"".join(parts)

    def __read_through_cache(self, size: int) -> bytes:
        """Return ``size`` bytes from the read position, fetching what the cache lacks, and advance the position."""
        # Serve the read from the cache when one cached range holds every requested byte.
        cached = self.__buffer.find_region(self.__pos, size)
        if cached is not None:
            self.__pos += len(cached)
            return cached

        fetch_start, fetch_end = self.__compute_fetch_range(self.__pos, size)
        if fetch_start < fetch_end:
            data = self.__fetch(fetch_start, fetch_end - fetch_start)
            self.__buffer.add_region(fetch_start, data)

        self.__buffer.seek(self.__pos)
        result = self.__buffer.read(size)

        if len(result) < size:
            raise RuntimeError(
                f"Incomplete read after fetch: got {len(result)}, expected {size}. "
                f"pos={self.__pos}, fetch_range=({fetch_start}, {fetch_end}). "
                f"This indicates a bug in fetch range calculation or buffer merge logic."
            )

        self.__pos += len(result)
        return result

    def readable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self.__pos = offset
        elif whence == 1:
            self.__pos += offset
        elif whence == 2:
            self.__pos = self.__size + offset
        return self.__pos

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.__pos

    def writable(self) -> bool:
        return False

    def __compute_fetch_range(self, start: int, min_size: int) -> tuple[int, int]:
        """Return the ``(fetch_start, fetch_end)`` byte range to fetch for a read of ``min_size`` bytes at ``start``.

        ``fetch_end`` is exclusive. The range is empty when there is nothing to fetch.
        """
        # Opening the reader caches the first 8 bytes, so this applies to reads of 9 to _MAGIC_CHECK_THRESHOLD bytes.
        if start == 0 and min_size <= _MAGIC_CHECK_THRESHOLD:
            return 0, min_size

        # A read in the file's last _FOOTER_READ_BEHIND_SIZE bytes fetches all of them instead of reading ahead.
        end_of_file_threshold = self.__size - _FOOTER_READ_BEHIND_SIZE
        if start >= end_of_file_threshold:
            fetch_start = max(0, self.__size - _FOOTER_READ_BEHIND_SIZE)
            fetch_end = self.__size
        else:
            fetch_start = start
            fetch_end = min(start + max(min_size, self.__read_ahead_size), self.__size)

        # Trim cached bytes off either end of the fetch. A cached region strictly inside the fetch is fetched again
        # rather than splitting the request in two; add_region merges the overlap.
        for region_start, region_end in self.__buffer.regions:
            # Move fetch_start to this region's end when it lies inside the region, whose bytes are cached, or
            # within _GAP_COALESCE_THRESHOLD bytes past it, so the fetch also covers that gap.
            if region_start <= fetch_start <= region_end + _GAP_COALESCE_THRESHOLD:
                fetch_start = region_end

            # Move fetch_end to this region's start under the same two conditions, mirrored.
            if region_start - _GAP_COALESCE_THRESHOLD <= fetch_end <= region_end:
                fetch_end = region_start

        if fetch_start >= fetch_end:
            return start, start

        return fetch_start, fetch_end

    def __fetch(self, start: int, length: int, stop: typing.Optional[threading.Event] = None) -> bytes:
        """Download ``length`` bytes at ``start`` in one range request, stopping at the end of the file.

        The response's status and ``Content-Range`` are checked before its body is read. A body that breaks off or
        stalls is requested again, whole, up to ``_BODY_READ_RETRIES`` times, after which ``MaxRetryError`` is raised
        with the last error as its reason, as ``urllib3`` raises it for a request whose own retries are spent. A body
        that ends before its last byte raises ``OSError``. Setting ``stop`` ends the request's ``Retry-After`` waits,
        which a request sent from a worker thread needs, since Ctrl-C interrupts only the main thread.
        """
        end = min(start + length - 1, self.__size - 1)
        what = f"range fetch bytes={start}-{end}"
        expected = end - start + 1
        waits = RetryAfterWaits(stop)
        retries = 0
        while True:
            resp = self.__request(f"bytes={start}-{end}", what, waits, preload_content=False)
            try:
                self.__check_content_range(resp, start, what)
                body = _read_body(resp, expected)
            except _BODY_BREAKS as error:
                if retries == _BODY_READ_RETRIES:
                    raise self.__endpoint.retries_spent(error) from None
                retries += 1
                continue
            finally:
                _release(resp)
            if len(body) < expected:
                raise OSError(f"The response to {what} ended after {len(body)} of its {expected} bytes")
            with self.__downloaded_bytes_lock:
                self.__downloaded_bytes += expected
            return body

    def __fetch_batches_parallel(self, batches: list[tuple[int, int]]) -> None:
        """Download each ``(start, end)`` batch, ends inclusive, into the cache, in parallel when there are several."""
        if not batches:
            return

        if len(batches) == 1:
            batch_start, batch_end = batches[0]
            data = self.__fetch(batch_start, batch_end - batch_start + 1)
            self.__buffer.add_region(batch_start, data)
            return

        def fetch_one(batch: tuple[int, int]) -> tuple[int, bytes]:
            batch_start, batch_end = batch
            return batch_start, self.__fetch(batch_start, batch_end - batch_start + 1, stop)

        results: list[tuple[int, bytes]] = []
        with (
            concurrent.futures.ThreadPoolExecutor(max_workers=len(batches)) as executor,
            _stop_waits_on_error() as stop,
        ):
            futures = [executor.submit(fetch_one, batch) for batch in batches]
            for future in concurrent.futures.as_completed(futures):
                results.append(future.result())

        # Insert in offset order so adjacent batches extend the buffer's regions
        # sequentially rather than triggering repeated merge copies.
        results.sort(key=lambda r: r[0])
        for start, data in results:
            self.__buffer.add_region(start, data)

    def __open(self) -> None:
        """Learn the file's size and fill the cache with the bytes an MCAP reader reads first.

        Fetches the file's first 8 bytes and its last ``_FOOTER_READ_BEHIND_SIZE`` bytes, and for a file of at most
        ``_SMALL_FILE_THRESHOLD`` bytes the rest of it. ``__init__`` gives the connection pools back when this raises.
        """
        # The first request's Content-Range header carries the file's size. The second asks for a suffix range,
        # which is the whole file when the file is smaller than _FOOTER_READ_BEHIND_SIZE. __request rejects an error
        # status before either body is read: an expired signed URL answers 403 with an error payload and no
        # Content-Range, which the check below would misreport as a server without Range support.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor, _stop_waits_on_error() as stop:
            head_future = executor.submit(
                self.__request,
                "bytes=0-7",
                "open-time magic-prefix request",
                RetryAfterWaits(stop),
                preload_content=True,
            )
            tail_future = executor.submit(
                self.__request,
                f"bytes=-{_FOOTER_READ_BEHIND_SIZE}",
                "open-time footer-suffix request",
                RetryAfterWaits(stop),
                preload_content=True,
            )
            head_resp = head_future.result()
            tail_resp = tail_future.result()
        self.__downloaded_bytes += len(head_resp.data) + len(tail_resp.data)

        url = _url_for_messages(self.__endpoint.url)
        content_range = head_resp.headers.get("Content-Range", "")
        # Content-Range header looks like: `bytes 0-7/<total>`
        if not content_range or "/" not in content_range:
            raise OSError(
                f"Server does not support HTTP Range requests. "
                f"Expected 'Content-Range' header in response, got: {head_resp.headers!r}. "
                f"URL: {url}"
            )
        try:
            self.__size = int(content_range.split("/")[-1])
        except ValueError:
            raise OSError(f"Failed to parse file size from Content-Range header: {content_range!r}. URL: {url}")

        self.__buffer = SparseBuffer(self.__size)
        self.__buffer.add_region(0, head_resp.data)

        # Cache the tail bytes only when a Content-Range of `bytes <start>-<end>/<total>` gives their offset.
        tail_start = self.__size
        tail_reaches_eof = False
        if tail_resp.data:
            tail_content_range = tail_resp.headers.get("Content-Range", "")
            range_spec = tail_content_range.split("/")[0].removeprefix("bytes").strip()
            try:
                tail_start = int(range_spec.split("-")[0])
                tail_end = int(range_spec.split("-")[1])
            except (ValueError, IndexError):
                tail_start = self.__size
            else:
                self.__buffer.add_region(tail_start, tail_resp.data)
                # A proxy that rewrites the suffix range can return bytes that stop short of the end of the file.
                tail_reaches_eof = tail_end == self.__size - 1

        if self.__size <= _SMALL_FILE_THRESHOLD:
            # The gap fetch below stops at tail_start, so the tail must reach the end of the file for the cache to
            # hold all of it.
            if not tail_reaches_eof:
                raise OSError(
                    f"Suffix-range (footer) response did not reach end of file: "
                    f"tail covers up to {tail_start}-?, file size is {self.__size}. "
                    f"The server/proxy returned an incomplete tail, which would leave "
                    f"a coverage gap at EOF. URL: {url}"
                )

            if tail_start > 8:
                # Fetch the bytes between the first 8 and the cached tail.
                remaining = self.__fetch(8, tail_start - 8)
                self.__buffer.add_region(8, remaining)

    def __check_content_range(self, resp: typing.Any, expected_start: int, what: str) -> None:
        """Check, from its status and headers, that a range response ``__request`` accepted holds the requested bytes.

        Raises ``OSError`` unless the body holds the bytes starting at ``expected_start`` of a file of the size learnt
        at open. A 206 response must carry a Content-Range whose start is ``expected_start`` and whose total is that
        size. A 200 response, sent by a server that ignored the Range header, holds the whole file, which starts with
        the requested bytes only when ``expected_start`` is 0; at any other offset, caching it would corrupt later
        reads.
        """
        url = _url_for_messages(self.__endpoint.url)
        status = getattr(resp, "status", None)
        if status == 200:
            if expected_start == 0:
                return
            raise OSError(
                f"HTTP 200 (full body) from {what}: the server ignored the Range header and "
                f"returned the whole object, which cannot be stored at nonzero offset "
                f"{expected_start} without corrupting the read. URL: {url}"
            )

        # __request rejected every status but 200 and 206, so this is a 206. Parse its Content-Range
        # (`bytes <start>-<end>/<total>`); a missing or malformed header leaves returned_start None, which fails the
        # comparison below.
        content_range = resp.headers.get("Content-Range", "")
        spec, _, total = content_range.partition("/")
        spec = spec.removeprefix("bytes").strip()
        try:
            returned_start: typing.Optional[int] = int(spec.split("-")[0])
        except (ValueError, IndexError):
            returned_start = None

        if returned_start != expected_start:
            raise OSError(
                f"Ranged {what} returned Content-Range {content_range!r} (start {returned_start}), "
                f"expected start {expected_start}; response cannot be trusted as the requested "
                f"bytes. URL: {url}"
            )
        # A URL the refresher returned can name another file than the one the reader opened.
        if total != str(self.__size):
            raise OSError(
                f"Ranged {what} returned Content-Range {content_range!r}, but the file the reader opened has "
                f"{self.__size} bytes; the URL names another file. URL: {url}"
            )

    def __request(self, range_header: str, what: str, waits: RetryAfterWaits, preload_content: bool) -> typing.Any:
        """Send a GET request with this ``Range`` header and return its response, which has status 200 or 206.

        With ``preload_content`` false the body is not read yet, and the caller passes the response to ``_release``
        once done with it. When the server refuses the URL as expired and the reader has a refresher, takes a fresh
        URL and sends the request to it once more. Raises for an error status as ``_raise_for_status`` describes.

        ``waits`` holds the time the request may still wait when answers ask it to. A request sent from a worker
        thread passes waits that a ``stop`` event ends, since Ctrl-C interrupts only the main thread.
        """
        endpoint = self.__endpoint
        resp = self.__send(endpoint, range_header, waits, preload_content)
        try:
            if self.__url_refresher is not None and _is_expired_refusal(resp, endpoint.url):
                _release(resp)
                endpoint = self.__refreshed_endpoint(endpoint, self.__url_refresher)
                resp = self.__send(endpoint, range_header, waits, preload_content)
            _raise_for_status(resp, what, endpoint.url)
        except BaseException:
            _release(resp)
            raise
        return resp

    def __send(
        self, endpoint: _Endpoint, range_header: str, waits: RetryAfterWaits, preload_content: bool
    ) -> typing.Any:
        """Send the request to ``endpoint``, again each time the server asks to wait, and return the last answer."""
        while True:
            resp = endpoint.request(range_header, preload_content)
            # An unread answer holds one of the host's shared connections. Read it before waiting, so that the
            # connection goes back to the pool open.
            if resp.status in RETRY_AFTER_STATUSES and not preload_content:
                resp.drain_conn()
            if not waits.wait(resp.status, resp.headers):
                return resp

    def __refreshed_endpoint(self, expired: _Endpoint, url_refresher: typing.Callable[[], str]) -> _Endpoint:
        """Return the endpoint that replaces ``expired``, calling ``url_refresher`` unless another request already has.

        Requests refused together all hold the same ``expired`` endpoint; the first to take the lock replaces it, and
        the rest find it replaced.
        """
        with self.__refresh_lock:
            if self.__endpoint is expired:
                self.__endpoint = self.__endpoint_for(url_refresher())
            return self.__endpoint

    def __endpoint_for(self, url: str) -> _Endpoint:
        """Build the endpoint for ``url``, taking the process's pool of connections to its host if the reader has not
        taken it already."""
        parsed = urllib.parse.urlparse(url)
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        origin = (parsed.scheme, parsed.netloc)
        if origin not in self.__pools:
            pool = _HOST_POOLS.take(*origin)
            self.__pools[origin] = (pool, weakref.finalize(self, _HOST_POOLS.give_back, pool, *origin))
        return _Endpoint(url=url, path=path, pool=self.__pools[origin][0])


def as_io_bytes(reader: HttpRangeReader) -> typing.IO[bytes]:
    """Return ``reader`` unchanged, typed as ``typing.IO[bytes]`` for type checkers.

    ``HttpRangeReader`` implements only the methods of ``typing.IO[bytes]`` that
    ``mcap.reader`` calls, such as ``read``, ``seek`` and ``tell``, so pass the result only to code that calls no
    others.

    Args:
        reader: Reader to pass where a ``typing.IO[bytes]`` is expected.
    """
    return typing.cast(typing.IO[bytes], reader)
