#!/usr/bin/env python3
"""Files on an AsteroidOS watch over BLE (Adafruit File Transfer, service 0xFEBB).

Remote paths are absolute and rooted at the watch user's home: ``/`` is
``/home/ceres``. The host must already be paired and trusted with the watch.

Silent on success except for ``ls`` and ``get -``; ``--json`` prints one JSON
document per command. On a terminal, or with ``--progress``, ``get`` and ``put``
show their progress on stderr. A ``get`` whose link breaks reconnects and goes on
where it was; if the watch stays away, the same command resumes it later. Exit status: 0 success, 1 the watch refused or the link
failed, 2 usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import stat
import struct
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
import app_bundle
import fts

INCOMING = "/.local/share/asteroid-deploy/incoming"
READ_CHUNK = fts.DEFAULT_READ_CHUNK
RETRIES = 5  # connections in a row that bring no byte before a get gives up
RETRY_DELAY = 5.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="watch-fs",
        description="Read and write files on an AsteroidOS watch over BLE. "
        "Remote '/' is /home/ceres.",
    )
    parser.add_argument("watch", help="paired watch address or advertised name")
    parser.add_argument("--adapter", metavar="HCI", help="BlueZ adapter, e.g. hci1")
    parser.add_argument("--scan-timeout", type=float, default=15, help="name lookup timeout (s)")
    parser.add_argument("--timeout", type=float, default=15, help="max wait for each reply (s)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--progress", action="store_true",
                        help="progress of get and put on stderr, also when it is no terminal")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ls", help="list a directory")
    p.add_argument("path", nargs="?", default="/")
    p = sub.add_parser("get", help="download a file ('-' writes to stdout)")
    p.add_argument("remote")
    p.add_argument("local", nargs="?", help="default: basename of REMOTE")
    p = sub.add_parser("put", help="upload a file")
    p.add_argument("local")
    p.add_argument("remote", help="destination file path (a trailing / appends the basename)")
    p.add_argument("--verify", action="store_true", help="read the file back and compare SHA-256")
    p = sub.add_parser("rm", help="delete a file or a directory recursively")
    p.add_argument("path")
    p = sub.add_parser("mkdir", help="create a directory and its parents")
    p.add_argument("path")
    p = sub.add_parser("mv", help="move or rename")
    p.add_argument("old")
    p.add_argument("new")
    p = sub.add_parser("install", help="install an app (.qml file, app directory or .aab bundle)")
    p.add_argument("source")
    p.add_argument("--app-id", help="default: file stem, or directory name without 'app-'")
    p.add_argument("--name", help="launcher label (default: app id)")
    p.add_argument("--icon", default="ios-apps-outline", help="launcher icon name")
    p.add_argument("--main", help="main QML file of a directory (default: its only .qml or main.qml)")
    p.add_argument("--install-timeout", type=float, default=90, help="max wait for the watch's verdict (s)")
    args = parser.parse_args(argv)
    for name in ("path", "remote", "old", "new"):
        value = getattr(args, name, None)
        if value is not None and not value.startswith("/"):
            parser.error(f"remote path {value!r} must be absolute (remote / is /home/ceres)")
    return args


def remote_target(local: str, remote: str) -> str:
    return remote + Path(local).name if remote.endswith("/") else remote


def local_target(remote: str, local: str | None) -> str:
    return local if local else (Path(remote.rstrip("/")).name or "download")


class Progress:
    """Bytes, rate and time left on stderr: one line rewritten on a terminal, else a line every 10 s."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.tty = sys.stderr.isatty()
        self.on = self.tty or args.progress
        self.first: tuple[float, int] | None = None
        self.shown = 0.0
        self.open = False

    def update(self, done: int, total: int) -> None:
        now = time.monotonic()
        if self.first is None:
            self.first, self.shown = (now, done), now
        if not self.on or (not self.tty and done < total and now - self.shown < 10):
            return
        self.shown = now
        text = f"{done / 1e6:.1f} of {total / 1e6:.1f} MB, {100 * done // total if total else 100} %"
        start, before = self.first
        if done > before and now > start:
            rate = (done - before) / (now - start)
            left = round((total - done) / rate)
            text += f", {rate / 1e3:.1f} kB/s" + (f", {left // 60}:{left % 60:02} left" if left else "")
        print(f"\r{text}\x1b[K" if self.tty else text, end="" if self.tty else "\n", file=sys.stderr, flush=True)
        self.open = self.tty

    def close(self) -> None:
        """End the rewritten line. The rate starts again after it: a reconnection is not transfer time."""
        if self.open:
            print(file=sys.stderr)
        self.open, self.first = False, None

    def note(self, text: str) -> None:
        self.close()
        if self.on:
            print(f"watch-fs: {text}", file=sys.stderr, flush=True)


class LocalError(RuntimeError):
    """This side cannot store the file: connecting again would not help."""


class Download:
    """A get that survives its connections.

    The bytes go to ``.NAME.SIZE-MTIME.part`` beside the target, which is replaced once all are there. Size and mtime
    are those of the file on the watch, so a later run resumes only the same version. Standard output and special
    files (``/dev/null``) get the bytes from memory instead.
    """

    def __init__(self, args: argparse.Namespace) -> None:
        self.remote = args.remote
        self.name = args.local if args.local == "-" else local_target(args.remote, args.local)
        # through a symbolic link, to replace the file and not the link
        self.target = None if self.name == "-" else Path(self.name).resolve()
        if self.target and self.target.is_dir():
            raise LocalError(f"{self.name} is a directory")
        if self.target and self.target.exists() and not self.target.is_file():
            self.special: Path | None = self.target
            self.target = None
        else:
            self.special = None
        self.progress = Progress(args)
        self.version: tuple[int, int] | None = None  # size and mtime on the watch
        self.part: Path | None = None
        self.store: io.BufferedRandom | io.BytesIO = io.BytesIO()
        self.done = 0

    def begin(self, version: tuple[int, int]) -> None:
        """Take what is already here of this version of the file; drop what is here of another."""
        if version == self.version:
            return
        self.store.close()
        self.store, self.done = io.BytesIO(), 0
        if self.target:
            try:
                prefix = f".{self.target.name}."
                part = self.target.with_name(f"{prefix}{version[0]}-{version[1]}.part")
                for other in self.target.parent.iterdir():
                    if (other != part and other.name.startswith(prefix)
                            and re.fullmatch(r"\d+-\d+\.part", other.name[len(prefix):])):
                        other.unlink()
                self.store = part.open("a+b")
                fcntl.flock(self.store, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise LocalError(f"another watch-fs is downloading {self.name}") from None
            except OSError as error:
                raise LocalError(str(error)) from error
            self.part = part
            self.done = self.store.seek(0, os.SEEK_END)
            if self.done > version[0]:
                self.store.truncate(0)
                self.done = 0
        self.version = version

    def add(self, data: bytes) -> None:
        assert self.version
        try:
            self.store.write(data)
            self.store.flush()
        except OSError as error:
            raise LocalError(str(error)) from error
        self.done += len(data)
        self.progress.update(self.done, self.version[0])

    def close(self) -> None:
        self.progress.close()
        self.store.close()  # and with it the lock

    def finish(self) -> dict | None:
        self.progress.close()
        self.store.seek(0)
        if self.name == "-":
            sys.stdout.buffer.write(self.store.read())
            sys.stdout.buffer.flush()
            return None
        digest = hashlib.sha256()
        while block := self.store.read(1 << 20):
            digest.update(block)
        try:
            if self.special:
                self.store.seek(0)
                self.special.write_bytes(self.store.read())
            elif self.target and self.part:
                if self.target.exists():
                    self.part.chmod(stat.S_IMODE(self.target.stat().st_mode))
                self.part.replace(self.target)
        except OSError as error:
            raise LocalError(str(error)) from error
        return {"local": self.name, "size": self.done, "sha256": digest.hexdigest()}


async def version_of(client: fts.Client, path: str) -> tuple[int, int] | None:
    """Size and mtime of a file on the watch; None when its directory does not list it."""
    parent, _, name = path.rpartition("/")
    with contextlib.suppress(fts.FtsError):
        for entry in await client.listdir(parent or "/"):
            if entry.name == name and not entry.is_dir:
                return entry.size, entry.mtime_ns
    return None


async def fetch(client: fts.Client, download: Download) -> dict | None:
    """Get what is missing of the file, chunk by chunk.

    Like ``fts.Client.read``, which returns only a whole file; fts.py itself has a copy in the server's repository,
    and the two must stay equal.
    """
    version = await version_of(client, download.remote)
    if version is None:  # the watch says what is wrong, or serves a file that it does not list
        data = await client.read(download.remote)
        download.begin((len(data), 0))
        download.add(data[download.done:])
        return download.finish()
    download.begin(version)
    size, path = version[0], download.remote.encode()
    download.progress.update(download.done, size)
    # A chunk is stored once the next reply has come in its place: BlueZ sends each notification once per
    # subscribed program of this host, to all of them, so with two a chunk of the right length holds the wrong bytes.
    chunk, at, command = b"", download.done, fts.READ
    async with client._lock:
        while at < size:
            want = min(READ_CHUNK, size - at)
            await client._write(
                fts.READ_REQ.pack(command, len(path), at, want) + path if command == fts.READ
                else fts.READ_PACING_REQ.pack(command, fts.OK, at, want))
            command = fts.READ_PACING
            _, status, offset, _total, length = await client._reply(fts.READ_REPLY, fts.READ_DATA)
            if status not in fts.STATUS_NAMES or offset != at or (status == fts.OK and not 0 < length <= want):
                raise fts.ProtocolError(f"read reply 0x{status:02x}, {length} bytes at {offset}, expected {want} at {at}")
            if status != fts.OK:
                raise fts.FtsError("read", download.remote, status)
            if chunk:
                download.add(chunk)
            chunk = await client._take(length)
            at += length
    after = await version_of(client, download.remote)  # also the reply that proves the last chunk
    if after is None or after[0] < size or (after[0] == size and after != version):
        raise fts.ProtocolError(f"{download.remote} changed during the transfer")
    if chunk:
        download.add(chunk)
    return download.finish()


async def run(args: argparse.Namespace, client: fts.Client, download: Download | None = None) -> object:
    """Execute one command; return the JSON-able result (None when there is nothing to say)."""
    if args.command == "ls":
        entries = await client.listdir(args.path)
        return [
            {"name": e.name, "type": "dir" if e.is_dir else "file", "size": e.size, "mtime_ns": e.mtime_ns}
            for e in entries
        ]
    if args.command == "get":
        return await fetch(client, download or Download(args))
    if args.command == "put":
        data = Path(args.local).read_bytes()
        target = remote_target(args.local, args.remote)
        start = time.monotonic()
        progress = Progress(args)
        try:
            await client.write(target, data, mtime_ns=Path(args.local).stat().st_mtime_ns, progress=progress.update)
        finally:
            progress.close()
        result = {
            "remote": target,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "seconds": round(time.monotonic() - start, 3),
        }
        if args.verify:
            back = await client.read(target)
            if back != data:
                raise fts.ProtocolError(
                    f"verify {target}: read back {len(back)} bytes, sha256 "
                    f"{hashlib.sha256(back).hexdigest()}, expected {result['sha256']}"
                )
            result["verified"] = True
        return result
    if args.command == "install":
        return await install(args, client)
    if args.command == "rm":
        await client.delete(args.path)
    elif args.command == "mkdir":
        await client.mkdir(args.path)
    elif args.command == "mv":
        await client.move(args.old, args.new)
    return None


def bundle_bytes(args: argparse.Namespace) -> bytes:
    source = Path(args.source)
    if source.suffix == ".aab":
        return source.read_bytes()
    app_id, files = app_bundle.read_app(source, app_id=args.app_id, name=args.name,
                                        icon=args.icon, main=args.main)
    return app_bundle.pack(app_id, files)


async def poll_pause() -> None:
    await asyncio.sleep(1)


async def install(args: argparse.Namespace, client: fts.Client) -> dict:
    """Upload as .part, rename to .aab (the watch's path unit installs it), await .result."""
    data = bundle_bytes(args)
    bundle = app_bundle.parse(data)
    stem = f"{INCOMING}/{bundle.app_id}"
    await client.mkdir(INCOMING)
    for stale in (f"{stem}.result", f"{stem}.aab"):
        try:
            await client.delete(stale)
        except fts.FtsError as error:
            if error.status != fts.ERROR_NO_FILE:
                raise
    await client.write(f"{stem}.part", data)
    await client.move(f"{stem}.part", f"{stem}.aab")
    deadline = time.monotonic() + args.install_timeout
    while True:
        try:
            raw = await client.read(f"{stem}.result")
            break
        except fts.FtsError as error:
            if error.status != fts.ERROR_NO_FILE or time.monotonic() > deadline:
                raise
        await poll_pause()
    await client.delete(f"{stem}.result")
    result = json.loads(raw)
    if result.get("status") != "installed":
        raise RuntimeError(f"install {bundle.app_id}: {result.get('error', result)}")
    return {**result, "size": len(data)}


def render(args: argparse.Namespace, result: object) -> None:
    if args.json:
        if result is not None:
            print(json.dumps(result))
        return
    if args.command == "ls":
        for e in result:  # type: ignore[attr-defined]
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["mtime_ns"] / 1e9))
            name = e["name"] + ("/" if e["type"] == "dir" else "")
            print(f"{e['size']:>10}  {stamp}  {name}")


@contextlib.asynccontextmanager
async def open_client(args: argparse.Namespace) -> AsyncIterator[fts.Client]:
    import ble_link

    async with ble_link.WatchLink(args.watch, args.adapter, scan_timeout=args.scan_timeout) as ble:
        char = ble.services.get_characteristic(fts.TRANSFER_UUID)
        if char is None:
            raise RuntimeError("watch does not offer the file transfer service (0xFEBB)")
        version_char = ble.services.get_characteristic(fts.VERSION_UUID)
        if version_char is not None:
            raw = await ble.read_gatt_char(version_char)
            version = struct.unpack("<I", bytes(raw).ljust(4, b"\0")[:4])[0]
            if version < fts.PROTOCOL_VERSION:
                raise RuntimeError(f"watch speaks file transfer v{version}, need v{fts.PROTOCOL_VERSION}")
        size = await ble_link.write_size(char)

        async def send(data: bytes) -> None:
            await asyncio.wait_for(ble.write_gatt_char(char, data, response=False), args.timeout)

        client = fts.Client(send, size, timeout=args.timeout)
        await ble.start_notify(char, lambda _, data: client.on_notify(data))
        try:
            yield client
        finally:
            # The watch drops a half-done command then. A link that another program holds stays up, and with it the
            # subscription, as long as this process runs.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ble.stop_notify(char), args.timeout)


async def connect_and_run(args: argparse.Namespace) -> object:
    if args.command != "get":
        async with open_client(args) as client:
            return await run(args, client)
    with contextlib.closing(Download(args)) as download:
        return await keep_getting(args, download)


async def keep_getting(args: argparse.Namespace, download: Download) -> object:
    """Connect until the file is complete, or the watch stays away."""
    failures = 0
    while True:
        before = download.done
        try:
            async with open_client(args) as client:
                return await run(args, client, download)
        except (fts.FtsError, LocalError):
            raise
        except Exception as error:  # a garbled stream too; Bleak raises its own types (BleakError, D-Bus errors)
            if download.version is None:  # the transfer never started: out of reach, no such service
                raise
            failures = 0 if download.done > before else failures + 1
            state = f"{error or type(error).__name__}; {download.done} of {download.version[0]} bytes received"
            if failures == RETRIES:
                raise RuntimeError(state + (", kept: the same command resumes" if download.part else "")) from error
            download.progress.note(f"{state}, reconnecting")
        await asyncio.sleep(RETRY_DELAY)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = asyncio.run(connect_and_run(args))
    except KeyboardInterrupt:
        return 130  # what a get received so far is kept
    except (fts.FtsError, fts.ProtocolError, TimeoutError, OSError, RuntimeError, app_bundle.BundleError) as error:
        if args.json:
            print(json.dumps({"error": str(error), "status": getattr(error, "status", None)}))
        print(f"watch-fs: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # noqa: BLE001 -- Bleak raises its own types (BleakError, D-Bus errors)
        print(f"watch-fs: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    render(args, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
