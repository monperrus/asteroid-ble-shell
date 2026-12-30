"""Open a Bleak connection to the watch that coexists with other holders of the link.

The laptop may already hold the watch's LE link (watch-autolock keeps it up),
or nothing may. Both must work, and a tool must leave the link as it found
it:

- an address is resolved to BlueZ's device object directly, because a
  connected watch does not advertise and Bleak's address scan would never
  find it; a name still needs a scan, so it only works while unconnected;
- a link that is down is brought up with a plain ``Device1.Connect``, not
  through Bleak: when another client (watch-autolock reconnecting) is
  connecting right now, BlueZ answers ``org.bluez.Error.InProgress``, and
  Bleak's error path would then send ``Device1.Disconnect``, which cancels
  that other client's connect (with a retry each second, the link stayed down
  for 37 s). ``InProgress`` is retried for as long as such a connect may take
  (watch-autolock's runs up to 30 s), and the resulting link counts as the
  other client's; ``org.bluez.Error.Failed: le-connection-abort-by-local``
  is retried too, up to ``ABORT_ATTEMPTS`` connects: the host's controller
  gives up on a link the watch already sees up (its shell starts), about one
  connect in ten on 2026-12-19, and the next Connect works;
- on exit, a link that existed before, or that another client was opening, is
  kept: Bleak would otherwise send ``Device1.Disconnect``, which drops the
  link for every client. So is a link a live program has registered as
  holding (see ``link_holders``): watch-autolock may lose the race to connect
  and still want the link. Any other link this tool opened is disconnected.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDBusError

OTHER_CONNECT_WAIT = 35.0  # seconds to wait out another client's Connect (busctl --timeout=30)
RETRY_DELAY = 1.0
DISCONNECT_TIMEOUT = 10.0
ABORT_ATTEMPTS = 4  # Device1.Connect calls while BlueZ answers le-connection-abort-by-local
TRANSIENT_ABORT = ("org.bluez.Error.Failed", "le-connection-abort-by-local")


def bluez_kwargs(adapter: str | None) -> dict:
    return {"bluez": {"adapter": adapter}} if adapter else {}


def device_path(address: str, adapter: str | None) -> str:
    return f"/org/bluez/{adapter or 'hci0'}/dev_{address.upper().replace(':', '_')}"


def pick_device_path(address: str, objects: dict[str, dict]) -> str | None:
    """The watch's object among BlueZ's (GetManagedObjects), on any adapter.

    A connected one first, then any known one; else the watch's path under the
    first adapter. None when BlueZ has no adapter at all. The adapter's name
    (hci0, hci1, ...) changes when a USB adapter is re-plugged or reset.
    """
    suffix = "/dev_" + address.upper().replace(":", "_")
    known = sorted(path for path, ifaces in objects.items()
                   if path.endswith(suffix) and "org.bluez.Device1" in ifaces)
    for path in known:
        connected = objects[path]["org.bluez.Device1"].get("Connected")
        if getattr(connected, "value", connected) is True:
            return path
    if known:
        return known[0]
    adapters = sorted(path for path, ifaces in objects.items() if "org.bluez.Adapter1" in ifaces)
    return adapters[0] + suffix if adapters else None


async def find_device_path(address: str, adapter: str | None) -> str:
    """device_path for a given adapter; without one, wherever BlueZ has the watch."""
    if adapter:
        return device_path(address, adapter)
    from dbus_fast import MessageType

    reply = await _bluez_call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
    if reply.message_type != MessageType.METHOD_RETURN:
        return device_path(address, None)
    return pick_device_path(address, reply.body[0]) or device_path(address, None)


async def resolve(watch: str, adapter: str | None, scan_timeout: float) -> BLEDevice:
    """An address needs no scan; a name is looked up among advertisements."""
    if ":" in watch:
        path = await find_device_path(watch, adapter)
        return BLEDevice(watch.upper(), None, {"path": path, "props": None})
    device = await BleakScanner.find_device_by_filter(
        lambda dev, adv: watch.casefold() in (dev.name or adv.local_name or "").casefold(),
        timeout=scan_timeout,
        **bluez_kwargs(adapter),
    )
    if device is None:
        raise RuntimeError(
            f"watch named {watch!r} was not found during scan "
            "(a connected watch does not advertise: pass its address)"
        )
    return device


async def _bluez_call(path: str, interface: str, member: str, signature: str = "",
                      body: list[Any] | None = None, timeout: float | None = None):
    from dbus_fast import BusType, Message
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        message = Message(destination="org.bluez", path=path, interface=interface,
                          member=member, signature=signature, body=body or [])
        return await asyncio.wait_for(bus.call(message), timeout)
    finally:
        bus.disconnect()


MAX_ATTRIBUTE_VALUE_SIZE = 512  # a GATT value; BlueZ drops longer Write Commands
MIN_WRITE_SIZE = 20  # an ATT MTU of 23, the least a link has


async def write_size(char: Any) -> int:
    """The longest Write Command ``char`` takes: BlueZ's live MTU less 3, at most 512.

    Bleak (3.1) takes GattCharacteristic1.MTU from the properties it got before
    the MTU exchange finished (23) and updates them on PropertiesChanged, which
    BlueZ 5.85 never sends on a reconnection: the characteristic objects are
    kept from the first connection, and their MTU-change callback stays on that
    connection's ATT (src/gatt-client.c, btd_gatt_client_connected; BlueZ master
    registers it again). Bleak's writes are then 20 bytes on a 517 link, 25
    times as many packets (2026-12-20: 9 kB in 22 s, 200 kB in 27 s once fixed).
    A Get of the property returns the exchanged value. Bleak's figure is the
    fallback.
    """
    from dbus_fast import MessageType

    size = getattr(char, "max_write_without_response_size", None)
    obj = getattr(char, "obj", None)  # Bleak on BlueZ: (D-Bus path, properties)
    path = obj[0] if isinstance(obj, tuple) and obj else None
    if path:
        with contextlib.suppress(Exception):
            reply = await _bluez_call(path, "org.freedesktop.DBus.Properties", "Get", "ss",
                                      ["org.bluez.GattCharacteristic1", "MTU"], timeout=5)
            if reply.message_type == MessageType.METHOD_RETURN:
                size = int(reply.body[0].value) - 3
    if not isinstance(size, int) or size < MIN_WRITE_SIZE:
        size = MIN_WRITE_SIZE
    return min(size, MAX_ATTRIBUTE_VALUE_SIZE)


class Busy(Exception):
    """Another program of this host has the characteristic: trying again later can help."""


async def subscribe(client: BleakClient, char: Any, callback: Callable[[Any, bytearray], None]) -> None:
    """Notifications of ``char`` for this program alone; ``Busy`` at once while another has them.

    BlueZ delivers a notification once per ``StartNotify`` client, each time to all of them: with two, both get every
    one twice, and their streams are garbled (2026-12-30). ``AcquireNotify`` it grants only to one, and takes back
    when that program ends, however it ends. It refuses with NotPermitted when the characteristic is acquired, and
    with InProgress when a ``StartNotify`` client has it.
    """
    try:
        await client.start_notify(char, callback, bluez={"use_start_notify": False})
    except BleakDBusError as error:
        if error.dbus_error in ("org.bluez.Error.NotPermitted", "org.bluez.Error.InProgress"):
            raise Busy("another program of this computer is using this service of the watch") from error
        raise


async def bluez_connected(path: str) -> bool:
    """Device1.Connected as BlueZ reports it; False when the device is unknown."""
    from dbus_fast import MessageType

    reply = await _bluez_call(path, "org.freedesktop.DBus.Properties", "Get", "ss",
                              ["org.bluez.Device1", "Connected"])
    return reply.message_type == MessageType.METHOD_RETURN and bool(reply.body[0].value)


async def bluez_connect(path: str, timeout: float) -> tuple[str, str] | None:
    """Device1.Connect; None on success, else the D-Bus error name and message. Never disconnects."""
    from dbus_fast import MessageType

    reply = await _bluez_call(path, "org.bluez.Device1", "Connect", timeout=timeout)
    if reply.message_type == MessageType.METHOD_RETURN:
        return None
    message = reply.body[0] if reply.body and isinstance(reply.body[0], str) else ""
    return reply.error_name or "", message


async def bring_up(path: str, timeout: float) -> bool:
    """Make sure the link is up; True when another client was connecting it meanwhile."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + OTHER_CONNECT_WAIT
    other = False
    aborts = 0
    while not await bluez_connected(path):
        try:
            error = await bluez_connect(path, timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"no connection to the watch within {timeout:g} s "
                "(out of range, or its Bluetooth is off)"
            ) from None
        if error is None:
            break
        name, message = error
        if error == TRANSIENT_ABORT:
            aborts += 1
            if aborts >= ABORT_ATTEMPTS:
                raise BleakDBusError(name, [f"{message} ({aborts} connects in a row)"])
        elif name != "org.bluez.Error.InProgress" or loop.time() >= deadline:
            raise BleakDBusError(name, [message] if message else [])
        else:
            other = True
        await asyncio.sleep(RETRY_DELAY)
    return other


async def connect(client: BleakClient, **kwargs: Any) -> bool:
    """Connect; True when another client was connecting the device meanwhile."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + OTHER_CONNECT_WAIT
    other = False
    while True:
        try:
            await client.connect(**kwargs)
            return other
        except BleakDBusError as error:
            if error.dbus_error != "org.bluez.Error.InProgress" or loop.time() >= deadline:
                raise
            other = True
            await asyncio.sleep(RETRY_DELAY)


def holders_dir(watch: str) -> Path:
    """Where programs that keep the watch's link up register, one file per pid.

    A holder (watch-autolock) creates ``$XDG_RUNTIME_DIR/ble-link-holders/<ADDRESS>/<pid>``
    while it runs. Stale files of dead processes are ignored.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "ble-link-holders" / watch.upper()


def link_holders(watch: str) -> list[int]:
    """Pids of live programs registered as holding the watch's link."""
    alive = []
    with contextlib.suppress(OSError):
        for entry in holders_dir(watch).iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                os.kill(int(entry.name), 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            alive.append(int(entry.name))
    return sorted(alive)


def keep_link(client: BleakClient) -> None:
    """Stop Bleak from disconnecting the device when the event loop shuts down.

    Bleak's BlueZ backend (checked on 3.0.2) runs a disconnect monitor task
    that sends Device1.Disconnect when asyncio.run() cancels it. Setting its
    event ends the task normally instead. Private API: if it moves, the cost
    is the old behaviour (a dropped link), not a failure.
    """
    backend = getattr(client, "_backend", None)
    event = getattr(backend, "_disconnect_monitor_event", None)
    if event is not None:
        event.set()


class WatchLink:
    """``async with WatchLink(watch, adapter) as client:`` -- a connected BleakClient.

    Extra keyword arguments go to BleakClient (e.g. ``disconnected_callback``).
    """

    def __init__(self, watch: str, adapter: str | None = None, *, scan_timeout: float = 15,
                 connect_timeout: float | None = None, **client_kwargs: Any) -> None:
        self.watch = watch
        self.adapter = adapter
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.client_kwargs = client_kwargs
        self.client: BleakClient | None = None
        self.preexisting = False

    async def __aenter__(self) -> BleakClient:
        target = await resolve(self.watch, self.adapter, self.scan_timeout)
        path = target.details["path"]
        self.preexisting = await bluez_connected(path)
        if not self.preexisting:
            self.preexisting = await bring_up(path, self.connect_timeout or 30)
        # The link is up now, so Bleak attaches to it without calling Connect.
        self.client = BleakClient(target, **self.client_kwargs, **bluez_kwargs(self.adapter))
        other = await connect(self.client, **({"timeout": self.connect_timeout} if self.connect_timeout else {}))
        self.preexisting = self.preexisting or other
        return self.client

    async def __aexit__(self, *exc: object) -> None:
        await self.release()

    async def release(self) -> None:
        client, self.client = self.client, None
        if client is None:
            return
        if self.preexisting or (":" in self.watch and link_holders(self.watch)):
            keep_link(client)
            return
        # This host's BlueZ can report a spurious EOFError while the link goes
        # down (see client/README.md); the link is down either way.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT)
