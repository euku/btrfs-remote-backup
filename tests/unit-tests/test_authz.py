"""polkit authorization asks about the D-Bus caller, never about the daemon.

Regression (system test S3 test_polkit_denies_*): the daemon passed its own
PID to polkit.  It runs as root, so every caller -- any local user, any SSH
session -- was authorized for backups, restores and configuration changes.
"""

from __future__ import annotations

import contextvars
from types import SimpleNamespace

import pytest
from dbus_fast import MessageType

from btrfs_remote_backup.daemon.authz import (
    ACTION_CONFIGURE,
    ACTION_RESTORE,
    CALLER,
    NotAuthorized,
    PolkitAuthorizer,
)
from btrfs_remote_backup.daemon.dbus_service import OBJECT_PATH, remember_caller


class FakeAuthority:
    def __init__(self, answer: bool = True, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[tuple] = []

    async def call_check_authorization(self, subject, action, details, flags, cancel_id):
        self.calls.append((subject, action, flags))
        if self.error:
            raise self.error
        return [self.answer, False, {}]


class FakeBus:
    def __init__(self, authority: FakeAuthority) -> None:
        self.authority = authority

    async def introspect(self, name, path):
        return None

    def get_proxy_object(self, name, path, introspection):
        return SimpleNamespace(get_interface=lambda iface: self.authority)


async def check_as(authorizer: PolkitAuthorizer, caller: str | None, action: str) -> None:
    token = CALLER.set(caller)
    try:
        await authorizer.check(action)
    finally:
        CALLER.reset(token)


async def test_polkit_is_asked_about_the_calling_bus_name():
    authority = FakeAuthority(answer=True)
    await check_as(PolkitAuthorizer(bus=FakeBus(authority)), ":1.42", ACTION_RESTORE)
    [(subject, action, _flags)] = authority.calls
    kind, details = subject
    assert kind == "system-bus-name"
    assert details["name"].value == ":1.42"
    assert action == ACTION_RESTORE


async def test_denied_caller_is_refused():
    authority = FakeAuthority(answer=False)
    with pytest.raises(NotAuthorized):
        await check_as(PolkitAuthorizer(bus=FakeBus(authority)), ":1.7", ACTION_CONFIGURE)


async def test_unknown_caller_is_refused_without_asking_polkit():
    authority = FakeAuthority(answer=True)
    with pytest.raises(NotAuthorized, match="cannot identify the caller"):
        await check_as(PolkitAuthorizer(bus=FakeBus(authority)), None, ACTION_CONFIGURE)
    assert authority.calls == []


async def test_polkit_failure_denies():
    # The daemon is root: falling back to "allow root" allowed everybody.
    authority = FakeAuthority(error=RuntimeError("polkitd is not running"))
    with pytest.raises(NotAuthorized):
        await check_as(PolkitAuthorizer(bus=FakeBus(authority)), ":1.9", ACTION_CONFIGURE)


def message(path: str, sender: str, kind=MessageType.METHOD_CALL):
    return SimpleNamespace(message_type=kind, path=path, sender=sender)


def test_remember_caller_records_the_sender_of_our_method_calls():
    context = contextvars.copy_context()
    assert context.run(remember_caller, message(OBJECT_PATH, ":1.5")) is None
    assert context.run(CALLER.get) == ":1.5"
    # A call to another object, or a signal, never leaves a stale caller.
    context.run(remember_caller, message("/other", ":1.6"))
    assert context.run(CALLER.get) is None
    context.run(remember_caller, message(OBJECT_PATH, ":1.5"))
    context.run(remember_caller, message(OBJECT_PATH, ":1.8", MessageType.SIGNAL))
    assert context.run(CALLER.get) == ":1.5"


async def test_async_method_task_sees_the_caller_recorded_before_dispatch():
    # The pattern dbus-fast follows: handlers run, then the coroutine of an
    # async method is wrapped in a task, which copies the current context.
    import asyncio

    seen: list[str | None] = []

    async def method():
        await asyncio.sleep(0)
        seen.append(CALLER.get())

    def dispatch(sender: str):
        remember_caller(message(OBJECT_PATH, sender))
        return asyncio.ensure_future(method())

    context = contextvars.copy_context()
    first = context.run(dispatch, ":1.10")
    second = context.run(dispatch, ":1.11")
    await asyncio.gather(first, second)
    assert seen == [":1.10", ":1.11"]


class UserBus:
    def __init__(self, reply=None, error: Exception | None = None) -> None:
        self.reply = reply
        self.error = error
        self.messages: list = []

    async def call(self, message):
        self.messages.append(message)
        if self.error:
            raise self.error
        return self.reply


async def caller_uid_as(authorizer: PolkitAuthorizer, caller: str | None):
    token = CALLER.set(caller)
    try:
        return await authorizer.caller_uid()
    finally:
        CALLER.reset(token)


async def test_caller_uid_asks_the_bus_about_the_caller():
    bus = UserBus(SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[1000]))
    assert await caller_uid_as(PolkitAuthorizer(bus=bus), ":1.42") == 1000
    [sent] = bus.messages
    assert sent.member == "GetConnectionUnixUser" and sent.body == [":1.42"]


async def test_caller_uid_is_unknown_without_a_caller_or_on_errors():
    ok = SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[1000])
    assert await caller_uid_as(PolkitAuthorizer(bus=UserBus(ok)), None) is None
    assert await caller_uid_as(PolkitAuthorizer(bus=None), ":1.1") is None
    failed = SimpleNamespace(message_type=MessageType.ERROR, body=["gone"])
    assert await caller_uid_as(PolkitAuthorizer(bus=UserBus(failed)), ":1.1") is None
    broken = UserBus(error=RuntimeError("bus closed"))
    assert await caller_uid_as(PolkitAuthorizer(bus=broken), ":1.1") is None
