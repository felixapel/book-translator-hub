"""HTTP transport with absolute deadlines across DNS, socket reads and writes."""
from __future__ import annotations

import socket as _socket
import threading as _threading
from dataclasses import dataclass
from typing import Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3 import PoolManager, ProxyManager
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util import connection as _urllib3_connection
from work_budget import WorkBudget, WorkBudgetExceeded


@dataclass(frozen=True)
class AuthorityDeadline:
    expires: float
    clock: Callable[[], float]

    def remaining_seconds(self) -> float:
        return max(0.0, self.expires - self.clock())

    def ensure_active(self) -> None:
        if self.remaining_seconds() == 0:
            raise TimeoutError("authentication authority deadline exceeded")


class ResolutionError(RuntimeError):
    """The bounded resolver could not return addresses."""


_AUTH_RESOLVER_SLOTS = _threading.BoundedSemaphore(8)
_PROVIDER_RESOLVER_SLOTS = _threading.BoundedSemaphore(8)


def bounded_getaddrinfo(
    hostname: str,
    port: int,
    *,
    budget: WorkBudget | AuthorityDeadline | None,
    resolver_slots,
    family: int = _socket.AF_UNSPEC,
) -> list[tuple]:
    """Resolve without allowing libc DNS latency to escape the request clock."""
    timeout = 5.0
    if budget is not None:
        budget.ensure_active()
        timeout = min(timeout, budget.remaining_seconds())
    if not resolver_slots.acquire(blocking=False):
        raise ResolutionError("upstream DNS capacity exhausted")
    outcome: dict[str, object] = {}
    completed = _threading.Event()

    def resolve() -> None:
        try:
            outcome["addresses"] = _socket.getaddrinfo(
                hostname, port, family=family, type=_socket.SOCK_STREAM
            )
        except Exception as exc:
            outcome["error"] = exc
        finally:
            completed.set()
            resolver_slots.release()

    try:
        worker = _threading.Thread(target=resolve, daemon=True)
        worker.start()
    except BaseException:
        resolver_slots.release()
        raise
    if timeout <= 0 or not completed.wait(timeout):
        if budget is not None:
            budget.ensure_active()
        raise ResolutionError("upstream DNS timed out")
    if budget is not None:
        budget.ensure_active()
    error = outcome.get("error")
    if error is not None:
        raise ResolutionError("upstream DNS failed") from error
    resolved = outcome.get("addresses")
    if not isinstance(resolved, list):
        raise ResolutionError("upstream DNS failed")
    return resolved


_HTTP_CALL_CONTEXT = _threading.local()


class _DeadlineSocket:
    """Socket proxy that applies the remaining wall-clock budget per I/O."""

    def __init__(self, sock, budget: WorkBudget | AuthorityDeadline, inactivity_timeout: float):
        self._sock = sock
        self._budget = budget
        self._inactivity_timeout = inactivity_timeout
        self._io_refs = 0
        self._closed = False

    def reset(self, budget: WorkBudget | AuthorityDeadline, inactivity_timeout: float) -> None:
        """Attach a reused pooled connection to the current request budget."""
        self._budget = budget
        self._inactivity_timeout = inactivity_timeout

    def _before_io(self) -> None:
        self._budget.ensure_active()
        remaining = self._budget.remaining_seconds()
        if remaining <= 0:
            raise WorkBudgetExceeded("deadline")
        self._sock.settimeout(min(self._inactivity_timeout, remaining))

    def recv(self, *args, **kwargs):
        self._before_io()
        return self._sock.recv(*args, **kwargs)

    def recv_into(self, *args, **kwargs):
        self._before_io()
        return self._sock.recv_into(*args, **kwargs)

    def send(self, *args, **kwargs):
        self._before_io()
        return self._sock.send(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        self._before_io()
        return self._sock.sendall(*args, **kwargs)

    def makefile(self, *args, **kwargs):
        # ``http.client`` reads status, headers, and body through makefile().
        # Reuse the stdlib implementation with this proxy as the SocketIO
        # target so every underlying recv_into() recomputes the time left.
        return _socket.socket.makefile(self, *args, **kwargs)

    def _decref_socketios(self) -> None:
        if self._io_refs > 0:
            self._io_refs -= 1
        if self._closed:
            self.close()

    def close(self) -> None:
        self._closed = True
        if self._io_refs <= 0:
            self._sock.close()

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _DeadlineConnectionMixin:
    """Install the deadline socket before urllib3 reads response headers."""

    def _new_conn(self):
        """Bound DNS for budgeted calls; use vetted addresses for custom endpoints."""
        pinned_host = getattr(_HTTP_CALL_CONTEXT, "pinned_host", None)
        pinned_addresses = getattr(
            _HTTP_CALL_CONTEXT, "pinned_addresses", None
        )
        budget = getattr(_HTTP_CALL_CONTEXT, "budget", None)
        if isinstance(budget, AuthorityDeadline):
            pinned_host = self._dns_host
            addresses = bounded_getaddrinfo(
                pinned_host, self.port, budget=budget, resolver_slots=_AUTH_RESOLVER_SLOTS
            )
            pinned_addresses = tuple(dict.fromkeys(item[4][0] for item in addresses))
        elif isinstance(budget, WorkBudget) and pinned_host is None and pinned_addresses is None:
            pinned_host = self._dns_host
            try:
                addresses = bounded_getaddrinfo(
                    pinned_host, self.port, budget=budget, resolver_slots=_PROVIDER_RESOLVER_SLOTS,
                    family=_urllib3_connection.allowed_gai_family(),
                )
            except ResolutionError as exc:
                raise NewConnectionError(self, "provider DNS resolution failed") from exc
            pinned_addresses = tuple(dict.fromkeys(item[4][0] for item in addresses))
        if pinned_host is None or pinned_addresses is None:
            return super()._new_conn()
        if self._dns_host.casefold() != pinned_host.casefold():
            raise NewConnectionError(
                self, "custom endpoint host differs from pinned resolution"
            )

        last_error: OSError | None = None
        non_timeout_error: OSError | None = None
        for address in pinned_addresses:
            try:
                timeout = self.timeout
                if budget is not None:
                    budget.ensure_active()
                    timeout = min(timeout, budget.remaining_seconds())
                sock = _urllib3_connection.create_connection(
                    (address, self.port),
                    timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
                if budget is not None:
                    try:
                        budget.ensure_active()
                        sock.settimeout(min(timeout, budget.remaining_seconds()))
                    except BaseException:
                        sock.close()
                        raise
                return sock
            except _socket.timeout as exc:
                last_error = exc
            except OSError as exc:
                non_timeout_error = exc
                last_error = exc
        if budget is not None:
            budget.ensure_active()
        if isinstance(last_error, _socket.timeout) and non_timeout_error is None:
            raise ConnectTimeoutError(
                self, f"Connection timed out. (connect timeout={self.timeout})"
            ) from last_error
        raise NewConnectionError(
            self, "failed to connect to a resolved upstream address"
        ) from (non_timeout_error or last_error)

    def _apply_call_budget(self) -> None:
        budget = getattr(_HTTP_CALL_CONTEXT, "budget", None)
        inactivity_timeout = getattr(
            _HTTP_CALL_CONTEXT, "inactivity_timeout", None)
        if budget is None or inactivity_timeout is None:
            raise RuntimeError("provider HTTP call is missing its work budget")
        if self.sock is None:
            return
        if isinstance(self.sock, _DeadlineSocket):
            self.sock.reset(budget, inactivity_timeout)
        else:
            self.sock = _DeadlineSocket(
                self.sock, budget, inactivity_timeout)

    def request(self, *args, **kwargs):
        # A keep-alive connection can already have a wrapped socket before the
        # next request body is sent. Refresh it with the new request budget.
        if self.sock is not None:
            self._apply_call_budget()
        return super().request(*args, **kwargs)

    def getresponse(self):
        # New sockets are connected inside request(); wrap them before the
        # first status/header byte is read.
        self._apply_call_budget()
        return super().getresponse()


class _DeadlineHTTPConnection(_DeadlineConnectionMixin, HTTPConnection):
    pass


class _DeadlineHTTPSConnection(_DeadlineConnectionMixin, HTTPSConnection):
    pass


class _DeadlineHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _DeadlineHTTPConnection


class _DeadlineHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _DeadlineHTTPSConnection


def _install_deadline_pools(manager) -> None:
    manager.pool_classes_by_scheme = dict(manager.pool_classes_by_scheme)
    manager.pool_classes_by_scheme.update({
        "http": _DeadlineHTTPConnectionPool,
        "https": _DeadlineHTTPSConnectionPool,
    })


class _DeadlinePoolManager(PoolManager):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _install_deadline_pools(self)


class _DeadlineProxyManager(ProxyManager):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _install_deadline_pools(self)


class _DeadlineHTTPAdapter(HTTPAdapter):
    """Requests adapter whose header/body reads share the WorkBudget clock."""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self._pool_connections = connections
        self._pool_maxsize = maxsize
        self._pool_block = block
        self.poolmanager = _DeadlinePoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            **pool_kwargs,
        )

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        if proxy in self.proxy_manager:
            return self.proxy_manager[proxy]
        if proxy.lower().startswith("socks"):
            raise requests.exceptions.InvalidSchema(
                "SOCKS proxies are not supported by the deadline transport")
        manager = _DeadlineProxyManager(
            proxy_url=proxy,
            proxy_headers=self.proxy_headers(proxy),
            num_pools=self._pool_connections,
            maxsize=self._pool_maxsize,
            block=self._pool_block,
            **proxy_kwargs,
        )
        self.proxy_manager[proxy] = manager
        return manager


class AuthorityAdapter(_DeadlineHTTPAdapter):
    def __init__(self, deadline: AuthorityDeadline):
        self.deadline = deadline
        super().__init__()

    def send(self, request, **kwargs):
        self.deadline.ensure_active()
        _HTTP_CALL_CONTEXT.budget = self.deadline
        _HTTP_CALL_CONTEXT.inactivity_timeout = kwargs["timeout"]
        try:
            return super().send(request, **kwargs)
        finally:
            del _HTTP_CALL_CONTEXT.budget
            del _HTTP_CALL_CONTEXT.inactivity_timeout
