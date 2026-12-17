# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import dataclasses
import functools
import http.client
import os
import select
import ssl
import sys
import threading
import time
import typing
import urllib.request
import urllib.response

from ..env import http_connection_reuse
from .tls import https_ssl_context

MAX_IDLE_SECONDS = 15.0
"""Number of seconds unused at or above which a connection is closed instead of carrying another request.

Servers, and network devices such as NAT gateways, close a connection that has been idle for long enough, some
without telling the client. A request sent on such a connection fails after it was sent, when the client cannot tell
whether the server acted on it. Load balancers and API gateways keep an idle connection for a minute or more.
"""

MAX_IDLE_PER_HOST = 32
"""Number of unused connections kept open to one host. Giving back one more closes the least recently used."""

_STDLIB_URLOPEN = urllib.request.urlopen

_Key = tuple[str, str, typing.Optional[str], tuple[tuple[str, str], ...]]
"""What a connection can be reused for: scheme, host and port, and the host and headers of a proxy tunnel if any."""


def open_url(request: urllib.request.Request, timeout: typing.Optional[float]) -> urllib.response.addinfourl:
    """Send ``request`` as ``urllib.request.urlopen`` does, on a connection an earlier request left open if one exists.

    Everything but the connection is ``urllib``'s: proxies from the environment, redirects, the response object, and
    the errors raised. A response gives its connection back once its body has been read to the end, and the next
    request to the same host, from any thread of the process, takes it. A response closed or dropped before then
    closes its connection.

    A connection is reused only if it was given back less than ``MAX_IDLE_SECONDS`` ago and the server has neither
    closed it nor sent anything on it since. A request is sent once, whichever connection carries it: a failure on a
    reused connection is raised as it is on a new one, and the caller decides whether to send the request again.

    ``urllib.request.urlopen`` itself is called, with a new connection, when ``ROBOTO_HTTP_CONNECTION_REUSE`` is ``0``,
    and when a test has replaced ``urllib.request.urlopen`` with a fake, so that the fake still receives the request.

    Args:
        request: Request to send.
        timeout: Seconds to wait to connect, and for each read. ``None`` waits indefinitely.
    """
    context = https_ssl_context()
    if urllib.request.urlopen is not _STDLIB_URLOPEN or not http_connection_reuse():
        return urllib.request.urlopen(request, timeout=timeout, context=context)  # noqa: S310
    # An opener for each call reads the proxy settings each time, as urlopen does when it is given a context.
    opener = urllib.request.build_opener(_HttpHandler(), _HttpsHandler(context))
    return opener.open(request, timeout=timeout)


class _HttpHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(_Lease, "http"), req)  # type: ignore[arg-type]


class _HttpsHandler(urllib.request.HTTPSHandler):
    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self.__context = context

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(_Lease, "https"), req, context=self.__context)  # type: ignore[arg-type]


class _Response(http.client.HTTPResponse):
    """Response that reports when its body ends, and whether its connection can then carry another request."""

    __on_body_end: typing.Optional[typing.Callable[[bool], None]] = None
    __closed_early = False

    def report_body_end_to(self, on_body_end: typing.Callable[[bool], None]) -> None:
        """Call ``on_body_end`` once, when the body has been read to the end or the response is closed.

        It is passed whether the connection is at the start of the next response: the body was read whole, and the
        server did not ask to close. A response with no body, such as a 204 or one to a HEAD, ends here, since
        callers have no reason to read it.
        """
        self.__on_body_end = on_body_end
        if self.length == 0:
            self.read()

    def close(self) -> None:
        if not self.isclosed():
            self.__closed_early = True
        super().close()

    def _close_conn(self) -> None:
        # http.client calls this when the body has been read to the end, when a read finds the body cut short, and
        # from close().
        try:
            super()._close_conn()  # type: ignore[misc]
        finally:
            on_body_end, self.__on_body_end = self.__on_body_end, None
            if on_body_end is not None:
                on_body_end(not self.__closed_early and not self.will_close and self.__was_read_whole())

    def __was_read_whole(self) -> bool:
        if self.chunked:
            # http.client closes a chunked response whose body is cut short or malformed while handling the error.
            return sys.exc_info()[1] is None
        # http.client counts a body with a Content-Length down to 0 as it is read.
        return self.length == 0


class _Lease:
    """Connection for one request, as ``urllib``'s ``AbstractHTTPHandler.do_open`` uses one.

    ``do_open`` builds its connection from the host, sends one request, reads the response head, and closes the
    connection's socket. Given this class to build, it sends the request on a reused connection when there is one,
    and finds no socket to close.
    """

    sock = None

    def __init__(self, scheme: str, host: str, timeout: typing.Optional[float], **connection_args: typing.Any):
        self.__scheme = scheme
        self.__host = host
        self.__timeout = timeout
        self.__connection_args = connection_args
        self.__tunnel: typing.Optional[tuple[str, dict[str, str]]] = None
        self.__connection: typing.Optional[http.client.HTTPConnection] = None
        self.__key: typing.Optional[_Key] = None

    def set_debuglevel(self, level: int) -> None:
        """Do nothing: ``do_open`` passes ``http.client.HTTPConnection.debuglevel``, which each connection has."""

    def set_tunnel(self, host: str, headers: typing.Optional[dict[str, str]] = None) -> None:
        self.__tunnel = (host, dict(headers or {}))

    def request(
        self,
        method: str,
        url: str,
        body: typing.Any = None,
        headers: typing.Optional[dict[str, str]] = None,
        *,
        encode_chunked: bool = False,
    ) -> None:
        # do_open adds "Connection: close" to every request.
        headers = {name: value for name, value in (headers or {}).items() if name.lower() != "connection"}
        tunnel_host, tunnel_headers = self.__tunnel if self.__tunnel is not None else (None, {})
        self.__key = (self.__scheme, self.__host, tunnel_host, tuple(sorted(tunnel_headers.items())))
        connection = _IDLE.take(self.__key)
        if connection is None:
            connection_class = http.client.HTTPSConnection if self.__scheme == "https" else http.client.HTTPConnection
            connection = connection_class(self.__host, timeout=self.__timeout, **self.__connection_args)
            connection.response_class = _Response
            if tunnel_host is not None:
                connection.set_tunnel(tunnel_host, headers=tunnel_headers)
        else:
            connection.timeout = self.__timeout
            connection.sock.settimeout(self.__timeout)
        self.__connection = connection
        connection.request(method, url, body, headers, encode_chunked=encode_chunked)

    def getresponse(self) -> http.client.HTTPResponse:
        connection, key = self.__connection, self.__key
        if connection is None or key is None:
            raise http.client.ResponseNotReady()
        response = connection.getresponse()
        # The response closes or gives back the connection from here on.
        self.__connection = None
        typing.cast(_Response, response).report_body_end_to(
            functools.partial(_IDLE.give_back, key, connection, os.getpid())
        )
        return response

    def close(self) -> None:
        connection, self.__connection = self.__connection, None
        if connection is not None:
            connection.close()


def _is_quiet(connection: http.client.HTTPConnection) -> bool:
    """Return whether the connection is open with nothing to read: the server has not closed it or sent anything.

    A connection that the server closed is readable, as is one it sent something on unasked, and neither can carry
    another request. An ``OSError`` or ``ValueError`` from the check counts as not quiet.
    """
    sock = connection.sock
    if sock is None:
        return False
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return False
        if hasattr(select, "poll"):
            # select.select refuses a file descriptor of 1024 or above, which a process with many open files has.
            poller = select.poll()
            poller.register(sock, select.POLLIN)
            return not poller.poll(0)
        readable, _, _ = select.select([sock], [], [], 0)
        return not readable
    except (OSError, ValueError):
        return False


@dataclasses.dataclass(frozen=True)
class _Idle:
    connection: http.client.HTTPConnection
    since: float
    """Wall-clock time the connection was given back.

    The monotonic clock stops while the process is suspended, as in a frozen AWS Lambda environment. The wall clock
    keeps running."""

    def has_expired(self, now: float) -> bool:
        """Return whether the connection has been unused for ``MAX_IDLE_SECONDS``, or the wall clock was set back."""
        return not 0 <= now - self.since < MAX_IDLE_SECONDS


class _IdleConnections:
    """The process's unused open connections, most recently used last, for the next request to each host.

    A connection is here only between one response's end and the next request, so one request at a time uses it.
    A forked child starts with none: a connection used from two processes would mix their responses.
    """

    def __init__(self) -> None:
        self.forget()

    def take(self, key: _Key) -> typing.Optional[http.client.HTTPConnection]:
        """Remove and return the most recently used connection for ``key`` that is still usable, or ``None``."""
        while True:
            with self.__lock:
                expired = self.__remove_expired()
                idle = self.__idle.get(key)
                candidate = idle.pop().connection if idle else None
            _close_all(expired)
            if candidate is None or _is_quiet(candidate):
                return candidate
            candidate.close()

    def give_back(
        self, key: _Key, connection: http.client.HTTPConnection, received_in_pid: int, reusable: bool
    ) -> None:
        """Keep ``connection`` for the next request to ``key`` if it is ``reusable``, and close it otherwise.

        A connection whose response arrived before the process forked is closed in the child, since the parent
        holds it too.
        """
        if not reusable or connection.sock is None or received_in_pid != os.getpid():
            connection.close()
            return
        with self.__lock:
            closing = self.__remove_expired()
            idle = self.__idle.setdefault(key, [])
            idle.append(_Idle(connection, time.time()))
            if len(idle) > MAX_IDLE_PER_HOST:
                closing.append(idle.pop(0).connection)
        _close_all(closing)

    def forget(self) -> None:
        """Drop every connection without closing it, and replace the lock.

        A forked child calls this. Its copies of the parent's sockets must not carry its requests, and a thread that
        does not exist in the child may have held the lock when the parent forked.
        """
        self.__lock = threading.Lock()
        self.__idle: dict[_Key, list[_Idle]] = {}

    def __remove_expired(self) -> list[http.client.HTTPConnection]:
        now = time.time()
        expired: list[http.client.HTTPConnection] = []
        for key in list(self.__idle):
            kept = []
            for idle in self.__idle[key]:
                if idle.has_expired(now):
                    expired.append(idle.connection)
                else:
                    kept.append(idle)
            if kept:
                self.__idle[key] = kept
            else:
                del self.__idle[key]
        return expired


def _close_all(connections: list[http.client.HTTPConnection]) -> None:
    for connection in connections:
        connection.close()


_IDLE = _IdleConnections()

if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_IDLE.forget)
