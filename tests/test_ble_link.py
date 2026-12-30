"""ble_link: leave the watch's link as it was found; retry InProgress and a transient abort."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

pytest.importorskip("bleak")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "client"))
import ble_link
from bleak.exc import BleakDBusError


class FakeBackend:
    def __init__(self) -> None:
        self._disconnect_monitor_event = asyncio.Event()


class FakeClient:
    instances: ClassVar[list[FakeClient]] = []
    failures: ClassVar[list[str]] = []

    def __init__(self, target, **kwargs) -> None:
        self.target, self.kwargs = target, kwargs
        self._backend = FakeBackend()
        self.connects = 0
        self.disconnected = False
        FakeClient.instances.append(self)

    async def connect(self, **kwargs) -> None:
        self.connects += 1
        if FakeClient.failures:
            raise BleakDBusError(FakeClient.failures.pop(0), [])

    async def disconnect(self) -> None:
        self.disconnected = True
        raise EOFError("spurious, as on this host")


@pytest.fixture
def fake(monkeypatch):
    FakeClient.instances.clear()
    FakeClient.failures = []
    monkeypatch.setattr(ble_link, "BleakClient", FakeClient)
    monkeypatch.setattr(ble_link, "RETRY_DELAY", 0)
    monkeypatch.setattr(ble_link, "OTHER_CONNECT_WAIT", 0.2)
    # connect_errors: answers of successive Device1.Connect calls (None = success);
    # other_up_after: the other client's link comes up after this many Connected reads.
    state = {"connected": False, "connect_errors": [], "connects": 0, "other_up_after": None, "reads": 0}

    async def bluez_connected(path: str) -> bool:
        state["path"] = path
        state["reads"] += 1
        if state["other_up_after"] is not None and state["reads"] > state["other_up_after"]:
            state["connected"] = True
        return state["connected"]

    async def bluez_connect(path: str, timeout: float) -> tuple[str, str] | None:
        state["connects"] += 1
        error = state["connect_errors"].pop(0) if state["connect_errors"] else None
        if error is None:
            state["connected"] = True
            return None
        return error if isinstance(error, tuple) else (error, "")

    monkeypatch.setattr(ble_link, "bluez_connected", bluez_connected)
    monkeypatch.setattr(ble_link, "bluez_connect", bluez_connect)
    return state


async def session(**kwargs) -> FakeClient:
    async with ble_link.WatchLink("43:43:a1:12:1f:ac", "hci1", **kwargs) as client:
        assert client.connects >= 1
    return client


def test_existing_link_is_kept(fake) -> None:
    fake["connected"] = True
    client = asyncio.run(session())
    assert not client.disconnected
    assert client._backend._disconnect_monitor_event.is_set()  # Bleak's exit-time Disconnect disarmed
    assert fake["path"] == "/org/bluez/hci1/dev_43_43_A1_12_1F_AC"
    assert client.target.details["path"] == fake["path"]


def test_link_opened_here_is_closed_despite_eoferror(fake) -> None:
    client = asyncio.run(session())
    assert fake["connects"] == 1
    assert client.disconnected


def test_existing_link_is_not_connected_again(fake) -> None:
    fake["connected"] = True
    asyncio.run(session())
    assert fake["connects"] == 0


def test_another_clients_connect_is_waited_out_not_cancelled(fake) -> None:
    # watch-autolock is reconnecting: Connect answers InProgress until its link is up.
    fake["connect_errors"] = ["org.bluez.Error.InProgress"] * 100
    fake["other_up_after"] = 3
    client = asyncio.run(session())
    assert fake["connects"] == 2  # InProgress twice, then the other link is seen up
    assert not client.disconnected  # the link is watch-autolock's
    assert client._backend._disconnect_monitor_event.is_set()


def test_failed_raw_connect_raises(fake) -> None:
    fake["connect_errors"] = ["org.bluez.Error.Failed"]
    with pytest.raises(BleakDBusError):
        asyncio.run(session())
    fake["connect_errors"] = ["org.bluez.Error.InProgress"] * 10**6
    with pytest.raises(BleakDBusError):
        asyncio.run(session())


def test_transient_abort_is_retried_and_the_link_closed_after(fake) -> None:
    # 2026-12-19: about one Connect in ten failed so, and the next one worked.
    fake["connect_errors"] = [ble_link.TRANSIENT_ABORT] * 2
    client = asyncio.run(session())
    assert fake["connects"] == 3
    assert client.disconnected  # the link is this session's own


def test_endless_abort_raises_with_bluez_message(fake) -> None:
    fake["connect_errors"] = [ble_link.TRANSIENT_ABORT] * 100
    with pytest.raises(BleakDBusError, match="le-connection-abort-by-local"):
        asyncio.run(session())
    assert fake["connects"] == ble_link.ABORT_ATTEMPTS


def test_other_failed_is_not_retried(fake) -> None:
    fake["connect_errors"] = [("org.bluez.Error.Failed", "br-connection-page-timeout")] * 5
    with pytest.raises(BleakDBusError, match="br-connection-page-timeout"):
        asyncio.run(session())
    assert fake["connects"] == 1


def test_inprogress_is_retried_and_the_link_left_to_its_opener(fake) -> None:
    # watch-autolock was reconnecting: the link it opens must survive this session.
    FakeClient.failures = ["org.bluez.Error.InProgress"] * 3
    client = asyncio.run(session())
    assert client.connects == 4
    assert not client.disconnected
    assert client._backend._disconnect_monitor_event.is_set()


def test_other_errors_and_endless_inprogress_raise(fake) -> None:
    FakeClient.failures = ["org.bluez.Error.Failed"]
    with pytest.raises(BleakDBusError):
        asyncio.run(session())
    FakeClient.failures = ["org.bluez.Error.InProgress"] * 10**6
    with pytest.raises(BleakDBusError):
        asyncio.run(session())


def test_client_kwargs_pass_through(fake) -> None:
    def callback(_):
        return None

    client = asyncio.run(session(disconnected_callback=callback))
    assert client.kwargs["disconnected_callback"] is callback
    assert client.kwargs["bluez"] == {"adapter": "hci1"}


def test_registered_holder_keeps_a_link_opened_here(fake, tmp_path, monkeypatch) -> None:
    # watch-autolock lost the race to connect but is registered as holding the link.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    holders = ble_link.holders_dir("43:43:a1:12:1f:ac")
    holders.mkdir(parents=True)
    (holders / str(os.getppid())).touch()
    client = asyncio.run(session())
    assert fake["connects"] == 1
    assert not client.disconnected
    assert client._backend._disconnect_monitor_event.is_set()


def test_stale_holder_files_are_ignored(fake, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    holders = ble_link.holders_dir("43:43:A1:12:1F:AC")
    holders.mkdir(parents=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (holders / str(dead.pid)).touch()
    (holders / str(os.getpid())).touch()  # this process does not count
    (holders / "notes.txt").touch()
    assert ble_link.link_holders("43:43:A1:12:1F:AC") == []
    assert asyncio.run(session()).disconnected


class Variant:
    def __init__(self, value) -> None:
        self.value = value


WATCH = "43:43:A1:12:1F:AC"
DEV = "dev_43_43_A1_12_1F_AC"


def objects(*entries: tuple[str, str, bool | None]) -> dict:
    """GetManagedObjects as dbus_fast returns it: path -> interface -> props."""
    out: dict = {}
    for path, iface, connected in entries:
        props = {} if connected is None else {"Connected": Variant(connected)}
        out.setdefault(path, {})[iface] = props
    return out


def test_watch_found_on_a_renumbered_adapter() -> None:
    # 2026-12-04: the laptop's USB adapter came back as hci1; a fixed hci0 path
    # made every Connect fail with UnknownObject.
    objs = objects(("/org/bluez/hci1", "org.bluez.Adapter1", None),
                   (f"/org/bluez/hci1/{DEV}", "org.bluez.Device1", False))
    assert ble_link.pick_device_path(WATCH, objs) == f"/org/bluez/hci1/{DEV}"


def test_connected_copy_wins_over_a_stale_one() -> None:
    objs = objects(("/org/bluez/hci0", "org.bluez.Adapter1", None),
                   ("/org/bluez/hci1", "org.bluez.Adapter1", None),
                   (f"/org/bluez/hci0/{DEV}", "org.bluez.Device1", False),
                   (f"/org/bluez/hci1/{DEV}", "org.bluez.Device1", True))
    assert ble_link.pick_device_path(WATCH.lower(), objs) == f"/org/bluez/hci1/{DEV}"


def test_unknown_watch_goes_under_the_first_adapter() -> None:
    objs = objects(("/org/bluez/hci2", "org.bluez.Adapter1", None),
                   ("/org/bluez/hci2/dev_11_22_33_44_55_66", "org.bluez.Device1", True))
    assert ble_link.pick_device_path(WATCH, objs) == f"/org/bluez/hci2/{DEV}"


def test_no_adapter_at_all() -> None:
    assert ble_link.pick_device_path(WATCH, {}) is None


def test_explicit_adapter_is_not_looked_up() -> None:
    assert asyncio.run(ble_link.find_device_path(WATCH, "hci3")) == f"/org/bluez/hci3/{DEV}"


def test_connect_timeout_is_named(fake, monkeypatch) -> None:
    async def hangs(path: str, timeout: float):
        raise asyncio.TimeoutError

    monkeypatch.setattr(ble_link, "bluez_connect", hangs)
    with pytest.raises(RuntimeError, match="no connection to the watch within"):
        asyncio.run(session())


def _char(path: str | None, bleak_size: int | None):
    from types import SimpleNamespace

    return SimpleNamespace(obj=(path, {}) if path else None, max_write_without_response_size=bleak_size)


def test_write_size_reads_bluez_live_mtu(monkeypatch) -> None:
    from types import SimpleNamespace

    from dbus_fast import MessageType

    calls = []

    async def call(path, interface, member, signature="", body=None, timeout=None):
        calls.append((path, body))
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[SimpleNamespace(value=517)])

    monkeypatch.setattr(ble_link, "_bluez_call", call)
    # Bleak 3.1 still says 20 on a 517 link: BlueZ's live value wins, capped at 512
    assert asyncio.run(ble_link.write_size(_char("/org/bluez/hci0/dev_X/char9c", 20))) == 512
    assert calls == [("/org/bluez/hci0/dev_X/char9c", ["org.bluez.GattCharacteristic1", "MTU"])]


def test_write_size_falls_back_to_bleak(monkeypatch) -> None:
    async def broken(*_a, **_k):
        raise OSError("no system bus")

    monkeypatch.setattr(ble_link, "_bluez_call", broken)
    assert asyncio.run(ble_link.write_size(_char("/p", 244))) == 244
    assert asyncio.run(ble_link.write_size(_char(None, None))) == 20
    assert asyncio.run(ble_link.write_size(_char(None, 600))) == 512


class Notifier:
    def __init__(self, error: str | None = None) -> None:
        self.error, self.kwargs = error, None

    async def start_notify(self, _char, _callback, **kwargs) -> None:
        self.kwargs = kwargs
        if self.error:
            raise ble_link.BleakDBusError(self.error, ["Notify acquired"])


def test_subscribe_is_exclusive() -> None:
    ble = Notifier()
    asyncio.run(ble_link.subscribe(ble, "char", print))
    assert ble.kwargs == {"bluez": {"use_start_notify": False}}  # AcquireNotify, which BlueZ grants to one program


@pytest.mark.parametrize("error", ["org.bluez.Error.NotPermitted", "org.bluez.Error.InProgress"])
def test_subscribe_says_when_another_program_has_it(error: str) -> None:
    with pytest.raises(ble_link.Busy, match="another program"):
        asyncio.run(ble_link.subscribe(Notifier(error), "char", print))
    assert not issubclass(ble_link.Busy, RuntimeError)  # watch-alarm exits 1 on those, 75 (retry later) on this


def test_subscribe_passes_other_errors_on() -> None:
    with pytest.raises(ble_link.BleakDBusError):
        asyncio.run(ble_link.subscribe(Notifier("org.bluez.Error.Failed"), "char", print))
