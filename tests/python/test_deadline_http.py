"""Deadline transport contracts for ``deadline_http``.

Covers absolute-deadline arithmetic, bounded DNS resolution, per-I/O socket
timeout clamping and refcounts, pinned-host enforcement, proxy schema
rejection, and thread-local cleanup in ``AuthorityAdapter.send``. DNS and
sockets are mocked; no real network or Docker is involved. The one real
socketpair test exercises ``makefile()`` refcount deferral end to end.
"""

from __future__ import annotations

import socket
import threading
import time
import unittest
from unittest import mock

import deadline_http
from deadline_http import (
    AuthorityDeadline,
    ResolutionError,
    _DeadlineSocket,
    bounded_getaddrinfo,
)
from requests.exceptions import InvalidSchema
from urllib3.exceptions import NewConnectionError
from work_budget import WorkBudget, WorkBudgetExceeded

_ADDRESSES = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))]


class _StubBudget:
    """Budget double with a frozen remaining time and a no-op deadline check."""

    def __init__(self, remaining, ensure_hook=None):
        self._remaining = remaining
        self._ensure_hook = ensure_hook
        self.ensure_calls = 0

    def remaining_seconds(self):
        return self._remaining

    def ensure_active(self):
        self.ensure_calls += 1
        if self._ensure_hook is not None:
            self._ensure_hook(self.ensure_calls)


def _work_budget(*, deadline_seconds=60.0, clock=None):
    kwargs = {}
    if clock is not None:
        kwargs["clock"] = clock
    return WorkBudget(
        max_attempts=10,
        max_input_bytes=100_000,
        max_output_tokens=10_000,
        deadline_seconds=deadline_seconds,
        **kwargs,
    )


def _blocking_resolver(release, addresses):
    def resolve(*_args, **_kwargs):
        release.wait(10)
        return addresses

    return resolve


def _wait_for_slot(slots, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if slots.acquire(blocking=False):
            return True
        time.sleep(0.005)
    return False


class _DeadlineHttpTestCase(unittest.TestCase):
    def tearDown(self):
        for attr in ("budget", "pinned_host", "pinned_addresses", "inactivity_timeout"):
            if hasattr(deadline_http._HTTP_CALL_CONTEXT, attr):
                delattr(deadline_http._HTTP_CALL_CONTEXT, attr)
        super().tearDown()


class AuthorityDeadlineTests(_DeadlineHttpTestCase):
    def test_remaining_seconds_counts_down_and_clamps_at_zero(self):
        now = [100.0]
        deadline = AuthorityDeadline(110.0, lambda: now[0])
        self.assertEqual(deadline.remaining_seconds(), 10.0)
        now[0] = 109.5
        self.assertEqual(deadline.remaining_seconds(), 0.5)
        now[0] = 110.0
        self.assertEqual(deadline.remaining_seconds(), 0.0)
        now[0] = 250.0
        self.assertEqual(deadline.remaining_seconds(), 0.0)

    def test_ensure_active_raises_timeout_error_at_and_after_expiry(self):
        now = [100.0]
        deadline = AuthorityDeadline(110.0, lambda: now[0])
        self.assertIsNone(deadline.ensure_active())
        now[0] = 109.999
        self.assertIsNone(deadline.ensure_active())
        for moment in (110.0, 250.0):
            now[0] = moment
            with self.subTest(moment=moment), self.assertRaises(TimeoutError) as error:
                deadline.ensure_active()
            self.assertEqual(
                str(error.exception), "authentication authority deadline exceeded"
            )


class BoundedGetaddrinfoTests(_DeadlineHttpTestCase):
    def test_happy_path_returns_addresses_and_releases_slot(self):
        slots = threading.BoundedSemaphore(1)
        budget = AuthorityDeadline(time.monotonic() + 30, time.monotonic)
        with mock.patch.object(
            deadline_http._socket, "getaddrinfo", return_value=_ADDRESSES
        ) as resolve:
            result = bounded_getaddrinfo(
                "example.test",
                443,
                budget=budget,
                resolver_slots=slots,
                family=socket.AF_INET,
            )
        self.assertIs(result, _ADDRESSES)
        resolve.assert_called_once_with(
            "example.test", 443, family=socket.AF_INET, type=socket.SOCK_STREAM
        )
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()

    def test_happy_path_without_budget_uses_unspec_family_by_default(self):
        slots = threading.BoundedSemaphore(1)
        with mock.patch.object(
            deadline_http._socket, "getaddrinfo", return_value=_ADDRESSES
        ) as resolve:
            result = bounded_getaddrinfo(
                "example.test", 443, budget=None, resolver_slots=slots
            )
        self.assertIs(result, _ADDRESSES)
        resolve.assert_called_once_with(
            "example.test", 443, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
        )

    def test_dns_failure_is_wrapped_as_resolution_error(self):
        slots = threading.BoundedSemaphore(1)
        failure = socket.gaierror("name resolution failed")
        with mock.patch.object(
            deadline_http._socket, "getaddrinfo", side_effect=failure
        ):
            with self.assertRaises(ResolutionError) as error:
                bounded_getaddrinfo(
                    "broken.example.test", 443, budget=None, resolver_slots=slots
                )
        self.assertEqual(str(error.exception), "upstream DNS failed")
        self.assertIs(error.exception.__cause__, failure)
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()

    def test_semaphore_exhaustion_rejects_without_resolving(self):
        slots = threading.BoundedSemaphore(1)
        self.assertTrue(slots.acquire(blocking=False))
        try:
            with mock.patch.object(deadline_http._socket, "getaddrinfo") as resolve:
                with self.assertRaises(ResolutionError) as error:
                    bounded_getaddrinfo(
                        "example.test", 443, budget=None, resolver_slots=slots
                    )
            self.assertEqual(
                str(error.exception), "upstream DNS capacity exhausted"
            )
            resolve.assert_not_called()
        finally:
            slots.release()

    def test_slow_lookup_times_out_and_releases_slot_when_worker_finishes(self):
        slots = threading.BoundedSemaphore(1)
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(
            deadline_http._socket,
            "getaddrinfo",
            side_effect=_blocking_resolver(release, _ADDRESSES),
        ):
            started = time.monotonic()
            with self.assertRaises(ResolutionError) as error:
                bounded_getaddrinfo(
                    "slow.example.test",
                    443,
                    budget=_StubBudget(0.05),
                    resolver_slots=slots,
                )
            elapsed = time.monotonic() - started
        self.assertEqual(str(error.exception), "upstream DNS timed out")
        self.assertLess(elapsed, 2.0)
        # The worker still owns the slot until its lookup actually finishes.
        self.assertFalse(slots.acquire(blocking=False))
        release.set()
        self.assertTrue(_wait_for_slot(slots))
        slots.release()

    def test_budget_expired_before_resolving_surfaces_without_consuming_slot(self):
        slots = threading.BoundedSemaphore(1)
        expired = AuthorityDeadline(10.0, lambda: 20.0)
        with mock.patch.object(deadline_http._socket, "getaddrinfo") as resolve:
            with self.assertRaises(TimeoutError):
                bounded_getaddrinfo(
                    "example.test", 443, budget=expired, resolver_slots=slots
                )
        resolve.assert_not_called()
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()

    def test_expired_work_budget_surfaces_directly_without_consuming_slot(self):
        slots = threading.BoundedSemaphore(1)
        now = [0.0]
        budget = _work_budget(deadline_seconds=5, clock=lambda: now[0])
        now[0] = 10.0
        with mock.patch.object(deadline_http._socket, "getaddrinfo") as resolve:
            with self.assertRaises(WorkBudgetExceeded) as error:
                bounded_getaddrinfo(
                    "example.test", 443, budget=budget, resolver_slots=slots
                )
        self.assertEqual(error.exception.reason, "deadline")
        resolve.assert_not_called()
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()

    def test_cancelled_work_budget_surfaces_its_reason_directly(self):
        slots = threading.BoundedSemaphore(1)
        budget = _work_budget()
        budget.cancel("request cancelled by client")
        with mock.patch.object(deadline_http._socket, "getaddrinfo") as resolve:
            with self.assertRaises(WorkBudgetExceeded) as error:
                bounded_getaddrinfo(
                    "example.test", 443, budget=budget, resolver_slots=slots
                )
        self.assertEqual(error.exception.reason, "request cancelled by client")
        resolve.assert_not_called()

    def test_budget_expiring_during_wait_surfaces_budget_exception(self):
        def expire_on_second_check(calls):
            if calls >= 2:
                raise TimeoutError("authentication authority deadline exceeded")

        slots = threading.BoundedSemaphore(1)
        release = threading.Event()
        self.addCleanup(release.set)
        budget = _StubBudget(0.05, ensure_hook=expire_on_second_check)
        with mock.patch.object(
            deadline_http._socket,
            "getaddrinfo",
            side_effect=_blocking_resolver(release, _ADDRESSES),
        ):
            with self.assertRaises(TimeoutError):
                bounded_getaddrinfo(
                    "slow.example.test", 443, budget=budget, resolver_slots=slots
                )
        release.set()
        self.assertTrue(_wait_for_slot(slots))
        slots.release()


class DeadlineSocketTests(_DeadlineHttpTestCase):
    def test_io_timeout_is_clamped_to_inactivity_timeout(self):
        inner = mock.Mock()
        inner.recv.return_value = b"data"
        wrapped = _DeadlineSocket(inner, _StubBudget(10.0), 2.0)
        self.assertEqual(wrapped.recv(4), b"data")
        inner.settimeout.assert_called_once_with(2.0)
        inner.recv.assert_called_once_with(4)

    def test_io_timeout_is_clamped_to_remaining_budget(self):
        inner = mock.Mock()
        inner.recv.return_value = b"data"
        wrapped = _DeadlineSocket(inner, _StubBudget(0.25), 2.0)
        self.assertEqual(wrapped.recv(4), b"data")
        inner.settimeout.assert_called_once_with(0.25)

    def test_every_io_method_applies_the_clamp_before_delegating(self):
        inner = mock.Mock()
        sentinel = object()
        inner.recv_into.return_value = 3
        inner.send.return_value = 3
        inner.sendall.return_value = sentinel
        wrapped = _DeadlineSocket(inner, _StubBudget(0.5), 9.0)
        self.assertEqual(wrapped.recv_into(b"buf"), 3)
        self.assertEqual(wrapped.send(b"abc"), 3)
        self.assertIs(wrapped.sendall(b"abc"), sentinel)
        self.assertEqual(
            inner.settimeout.call_args_list,
            [mock.call(0.5), mock.call(0.5), mock.call(0.5)],
        )

    def test_expired_work_budget_blocks_io_before_any_delegation(self):
        now = [0.0]
        budget = _work_budget(deadline_seconds=5, clock=lambda: now[0])
        now[0] = 10.0
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, budget, 2.0)
        with self.assertRaises(WorkBudgetExceeded) as error:
            wrapped.recv(4)
        self.assertEqual(error.exception.reason, "deadline")
        inner.recv.assert_not_called()
        inner.settimeout.assert_not_called()

    def test_zero_remaining_with_passing_check_still_blocks_io(self):
        # A budget whose ensure_active passes must still stop I/O at zero
        # remaining time with WorkBudgetExceeded("deadline").
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, _StubBudget(0.0), 2.0)
        with self.assertRaises(WorkBudgetExceeded) as error:
            wrapped.send(b"abc")
        self.assertEqual(error.exception.reason, "deadline")
        self.assertEqual(str(error.exception), "Work budget exhausted: deadline")
        inner.send.assert_not_called()
        inner.settimeout.assert_not_called()

    def test_expired_authority_deadline_blocks_io_with_timeout_error(self):
        inner = mock.Mock()
        wrapped = _DeadlineSocket(
            inner, AuthorityDeadline(5.0, lambda: 10.0), 2.0
        )
        with self.assertRaises(TimeoutError):
            wrapped.recv(4)
        inner.recv.assert_not_called()
        inner.settimeout.assert_not_called()

    def test_reset_reattaches_new_budget_and_inactivity_timeout(self):
        inner = mock.Mock()
        inner.recv.return_value = b"data"
        first = _StubBudget(10.0)
        second = _StubBudget(0.5)
        wrapped = _DeadlineSocket(inner, first, 2.0)
        wrapped.reset(second, 30.0)
        self.assertIs(wrapped._budget, second)
        self.assertEqual(wrapped._inactivity_timeout, 30.0)
        self.assertEqual(wrapped.recv(4), b"data")
        inner.settimeout.assert_called_once_with(0.5)

    def test_close_without_makefile_refs_closes_inner_socket_immediately(self):
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, _StubBudget(10.0), 2.0)
        wrapped.close()
        self.assertTrue(wrapped._closed)
        inner.close.assert_called_once_with()

    def test_decref_defers_real_close_while_makefile_refs_exist(self):
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, _StubBudget(10.0), 2.0)
        wrapped._io_refs = 2
        wrapped.close()
        self.assertTrue(wrapped._closed)
        inner.close.assert_not_called()
        wrapped._decref_socketios()
        self.assertEqual(wrapped._io_refs, 1)
        inner.close.assert_not_called()
        wrapped._decref_socketios()
        self.assertEqual(wrapped._io_refs, 0)
        inner.close.assert_called_once_with()

    def test_decref_without_close_never_closes_inner_socket(self):
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, _StubBudget(10.0), 2.0)
        wrapped._io_refs = 2
        wrapped._decref_socketios()
        wrapped._decref_socketios()
        self.assertEqual(wrapped._io_refs, 0)
        self.assertFalse(wrapped._closed)
        inner.close.assert_not_called()

    def test_decref_at_zero_refs_stays_at_zero(self):
        inner = mock.Mock()
        wrapped = _DeadlineSocket(inner, _StubBudget(10.0), 2.0)
        wrapped._decref_socketios()
        self.assertEqual(wrapped._io_refs, 0)
        inner.close.assert_not_called()

    def test_makefile_ref_defers_real_close_on_a_real_socketpair(self):
        reader, writer = socket.socketpair()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        budget = AuthorityDeadline(time.monotonic() + 30, time.monotonic)
        wrapped = _DeadlineSocket(reader, budget, 5.0)
        stream = wrapped.makefile("rb")
        self.addCleanup(stream.close)
        self.assertEqual(wrapped._io_refs, 1)
        wrapped.close()
        self.assertNotEqual(reader.fileno(), -1)
        writer.sendall(b"ok")
        self.assertEqual(stream.read(2), b"ok")
        stream.close()
        self.assertEqual(reader.fileno(), -1)


class DeadlineConnectionTests(_DeadlineHttpTestCase):
    def test_pinned_host_mismatch_rejects_with_new_connection_error(self):
        connection = deadline_http._DeadlineHTTPSConnection(
            "other.example.test", 443, timeout=1
        )
        with mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT, "budget", _work_budget(), create=True
        ), mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT,
            "pinned_host",
            "pinned.example.test",
            create=True,
        ), mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT,
            "pinned_addresses",
            ("192.0.2.10",),
            create=True,
        ), mock.patch.object(
            deadline_http._urllib3_connection, "create_connection"
        ) as connect:
            with self.assertRaises(NewConnectionError):
                connection._new_conn()
        connect.assert_not_called()

    def test_pinned_host_matching_under_casefold_connects_to_pinned_address(self):
        connection = deadline_http._DeadlineHTTPSConnection(
            "Provider.Example.Test", 443, timeout=1
        )
        sock = mock.Mock()
        with mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT, "budget", _work_budget(), create=True
        ), mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT,
            "pinned_host",
            "provider.example.test",
            create=True,
        ), mock.patch.object(
            deadline_http._HTTP_CALL_CONTEXT,
            "pinned_addresses",
            ("192.0.2.10",),
            create=True,
        ), mock.patch.object(
            deadline_http._urllib3_connection, "create_connection", return_value=sock
        ) as connect:
            self.assertIs(connection._new_conn(), sock)
        self.assertEqual(connect.call_args.args[0], ("192.0.2.10", 443))

    def test_proxy_manager_for_rejects_socks_schemes(self):
        adapter = deadline_http._DeadlineHTTPAdapter()
        for proxy in (
            "socks5://127.0.0.1:1080",
            "socks5h://127.0.0.1:1080",
            "SOCKS5://127.0.0.1:1080",
            "socks4://127.0.0.1:1080",
        ):
            with self.subTest(proxy=proxy), self.assertRaises(InvalidSchema):
                adapter.proxy_manager_for(proxy)

    def test_proxy_manager_for_http_proxy_returns_deadline_manager(self):
        adapter = deadline_http._DeadlineHTTPAdapter()
        manager = adapter.proxy_manager_for("http://127.0.0.1:8080")
        self.assertIsInstance(manager, deadline_http._DeadlineProxyManager)
        self.assertIs(manager, adapter.proxy_manager_for("http://127.0.0.1:8080"))


class AuthorityAdapterSendTests(_DeadlineHttpTestCase):
    def _adapter(self):
        deadline = AuthorityDeadline(time.monotonic() + 30, time.monotonic)
        return deadline_http.AuthorityAdapter(deadline), deadline

    def _assert_context_clean(self):
        self.assertFalse(hasattr(deadline_http._HTTP_CALL_CONTEXT, "budget"))
        self.assertFalse(
            hasattr(deadline_http._HTTP_CALL_CONTEXT, "inactivity_timeout")
        )

    def test_send_sets_context_for_the_call_and_cleans_it_afterwards(self):
        adapter, deadline = self._adapter()
        sentinel = mock.Mock()
        observed = {}

        def fake_send(*_args, **_kwargs):
            observed["budget"] = getattr(
                deadline_http._HTTP_CALL_CONTEXT, "budget", None
            )
            observed["inactivity_timeout"] = getattr(
                deadline_http._HTTP_CALL_CONTEXT, "inactivity_timeout", None
            )
            return sentinel

        with mock.patch.object(
            deadline_http.HTTPAdapter, "send", side_effect=fake_send
        ):
            result = adapter.send(mock.Mock(), timeout=7)
        self.assertIs(result, sentinel)
        self.assertIs(observed["budget"], deadline)
        self.assertEqual(observed["inactivity_timeout"], 7)
        self._assert_context_clean()

    def test_send_cleans_context_in_finally_even_when_super_send_raises(self):
        adapter, _deadline = self._adapter()
        with mock.patch.object(
            deadline_http.HTTPAdapter,
            "send",
            side_effect=RuntimeError("upstream exploded"),
        ):
            with self.assertRaises(RuntimeError):
                adapter.send(mock.Mock(), timeout=7)
        self._assert_context_clean()

    def test_send_with_expired_deadline_raises_before_touching_context(self):
        expired = AuthorityDeadline(10.0, lambda: 20.0)
        adapter = deadline_http.AuthorityAdapter(expired)
        with mock.patch.object(deadline_http.HTTPAdapter, "send") as super_send:
            with self.assertRaises(TimeoutError):
                adapter.send(mock.Mock(), timeout=7)
        super_send.assert_not_called()
        self._assert_context_clean()


if __name__ == "__main__":
    unittest.main()
