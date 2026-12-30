"""watch-fs commands against the server model (no Bluetooth)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_fts import Link

_spec = importlib.util.spec_from_file_location(
    "watch_fs", Path(__file__).resolve().parent.parent / "client" / "watch-fs.py"
)
watch_fs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch_fs)


@pytest.fixture
def env(tmp_path: Path, monkeypatch, make_server):
    root, local = tmp_path / "watch", tmp_path / "host"
    root.mkdir()
    local.mkdir()
    monkeypatch.chdir(local)
    link = Link(make_server(root, notify_size=64, free_space=512), 64)

    def cli(*argv: str):
        args = watch_fs.parse_args(["AA:BB:CC:DD:EE:FF", *argv])
        result = asyncio.run(watch_fs.run(args, link.client))
        watch_fs.render(args, result)
        return result

    return cli, root, local


def test_put_get_ls_mv_rm(env, capsys) -> None:
    cli, root, local = env
    data = os.urandom(3_000)
    (local / "trace.bin").write_bytes(data)
    cli("mkdir", "/traces")
    assert cli("put", "trace.bin", "/traces/", "--verify")["verified"] is True
    assert (root / "traces/trace.bin").read_bytes() == data
    capsys.readouterr()
    cli("ls", "/traces")
    assert capsys.readouterr().out.rstrip().endswith("trace.bin")
    cli("--json", "ls", "/")
    assert json.loads(capsys.readouterr().out) == [
        {"name": "traces", "type": "dir", "size": 0, "mtime_ns": (root / "traces").stat().st_mtime_ns}
    ]
    cli("mv", "/traces/trace.bin", "/traces/t.bin")
    result = cli("get", "/traces/t.bin")
    assert (local / "t.bin").read_bytes() == data and result["size"] == 3_000
    cli("rm", "/traces")
    assert list(root.iterdir()) == []
    assert capsys.readouterr().out == ""  # silent on success


def test_put_preserves_local_mtime(env) -> None:
    cli, root, local = env
    (local / "a").write_bytes(b"x")
    os.utime(local / "a", ns=(1_600_000_000_000_000_000,) * 2)
    cli("put", "a", "/a")
    assert (root / "a").stat().st_mtime_ns == 1_600_000_000_000_000_000


def test_relative_remote_path_is_a_usage_error() -> None:
    with pytest.raises(SystemExit) as raised:
        watch_fs.parse_args(["AA:BB:CC:DD:EE:FF", "ls", "traces"])
    assert raised.value.code == 2


def test_main_reports_refusal_with_status(env, monkeypatch, capsys) -> None:
    _ = env  # chdir into the host dir

    async def fake_connect(args):
        raise watch_fs.fts.FtsError("read", "/missing", watch_fs.fts.ERROR_NO_FILE)

    monkeypatch.setattr(watch_fs, "connect_and_run", fake_connect)
    assert watch_fs.main(["AA:BB:CC:DD:EE:FF", "--json", "get", "/missing"]) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["status"] == 3
    assert "no such file" in out.err


def test_install_uploads_renames_and_reports_the_watch_verdict(env, monkeypatch, capsys) -> None:
    import asteroid_app_install as installer

    cli, root, local = env
    (local / "app-demo").mkdir()
    (local / "app-demo/demo.qml").write_text("import QtQuick\nItem {}\n")
    restarts = []

    async def watch_side_runs_path_unit() -> None:  # what asteroid-app-deploy.path triggers
        installer.process_incoming(root, lambda: restarts.append(1) or True)

    monkeypatch.setattr(watch_fs, "poll_pause", watch_side_runs_path_unit)
    result = cli("install", "app-demo", "--name", "Demo")
    assert result["status"] == "installed" and result["app_id"] == "demo"
    assert (root / ".local/share/applications/demo.desktop").read_text().count("Name=Demo") == 1
    assert sorted(p.name for p in (root / ".local/share/asteroid-deploy/incoming").iterdir()) == []
    assert restarts == [1]
    assert capsys.readouterr().out == ""

    (local / "broken.aab").write_bytes(b"ASTDFU1\0garbage")
    with pytest.raises(watch_fs.app_bundle.BundleError):
        cli("install", "broken.aab")


class Flaky:
    """connect_and_run's link to a server model: each connection breaks after its number of notified bytes (None: never)."""

    def __init__(self, server, budgets: list) -> None:
        self.server, self.budgets, self.connections = server, budgets, 0
        self.before = lambda n: None

    @contextlib.asynccontextmanager
    async def __call__(self, _args):
        self.before(self.connections)
        self.connections += 1
        budget = self.budgets.pop(0) if self.budgets else None
        if budget == "down":
            raise RuntimeError("no connection to the watch")
        self.server.reset()  # the watch does it when the client unsubscribes
        self.server.notifications.clear()
        twice = budget if isinstance(budget, range) else range(0)  # the replies that arrive twice
        left, replies = [None if twice else budget], [0]

        async def send(data: bytes) -> None:
            self.server.feed(data)
            if self.server.notifications:
                replies[0] += 1
                if replies[0] in twice:
                    pairs = [self.server.notifications[i:i + 2] for i in range(0, len(self.server.notifications), 2)]
                    self.server.notifications[:] = [n for pair in pairs for n in pair * 2]
            while self.server.notifications:
                out = self.server.notifications.pop(0)
                if left[0] is not None:
                    left[0] -= len(out)
                    if left[0] < 0:
                        return  # a stall: the watch goes mute, as on 2026-12-30
                client.on_notify(out)

        client = watch_fs.fts.Client(send, 64, timeout=0.05)
        yield client


@pytest.fixture
def flaky(tmp_path: Path, monkeypatch, make_server):
    root, local = tmp_path / "watch", tmp_path / "host"
    root.mkdir()
    local.mkdir()
    monkeypatch.chdir(local)
    monkeypatch.setattr(watch_fs, "RETRY_DELAY", 0)
    monkeypatch.setattr(watch_fs, "READ_CHUNK", 1000)

    def make(*budgets):
        link = Flaky(make_server(root, notify_size=64, free_space=512), list(budgets))
        monkeypatch.setattr(watch_fs, "open_client", link)
        return link

    return make, root, local


def main(*argv: str) -> int:
    return watch_fs.main(["AA:BB:CC:DD:EE:FF", *argv])


def test_get_resumes_after_the_link_stalls(flaky, capsys) -> None:
    make, root, local = flaky
    data = os.urandom(10_000)
    (root / "n.bin").write_bytes(data)
    link = make(4_000, "down", 3_000)
    assert main("--json", "get", "/n.bin") == 0
    assert (local / "n.bin").read_bytes() == data and link.connections == 4
    assert json.loads(capsys.readouterr().out)["sha256"] == hashlib.sha256(data).hexdigest()
    assert [p.name for p in local.iterdir()] == ["n.bin"]


def test_a_failed_get_keeps_its_bytes_and_the_next_run_uses_them(flaky, capsys) -> None:
    make, root, local = flaky
    data = os.urandom(10_000)
    (root / "n.bin").write_bytes(data)
    (local / "n.bin").write_bytes(b"old")
    make(6_000, *["down"] * 50)
    assert main("get", "/n.bin") == 1
    assert "of 10000 bytes" in capsys.readouterr().err
    assert (local / "n.bin").read_bytes() == b"old"  # never a truncated file under the final name
    kept = next(p for p in local.iterdir() if p.name.endswith(".part")).stat().st_size
    assert 4_000 <= kept < 6_000
    make(10_000 - kept + 1_000, "down", "down", "down", "down", "down")  # too little for the whole file
    assert main("get", "/n.bin") == 0
    assert (local / "n.bin").read_bytes() == data and len(list(local.iterdir())) == 1


def test_get_starts_over_when_the_file_on_the_watch_changed(flaky) -> None:
    make, root, local = flaky
    new = os.urandom(10_000)
    (root / "n.bin").write_bytes(os.urandom(10_000))
    os.utime(root / "n.bin", (1, 1))
    link = make(5_000)
    link.before = lambda n: (root / "n.bin").write_bytes(new) if n == 1 else None
    assert main("get", "/n.bin") == 0
    assert (local / "n.bin").read_bytes() == new and len(list(local.iterdir())) == 1


def test_get_stops_when_the_watch_stays_away_or_refuses(flaky) -> None:
    make, root, local = flaky
    link = make("down")
    assert main("get", "/n.bin") == 1 and link.connections == 1  # out of reach from the start: no retry
    link = make()
    assert main("get", "/missing") == 1 and link.connections == 1
    assert list(local.iterdir()) == []
    (root / "n.bin").write_bytes(b"x" * 9_000)
    link = make(3_000, *["down"] * 50)
    assert main("get", "/n.bin") == 1 and link.connections == 1 + watch_fs.RETRIES


@pytest.mark.parametrize("size", [0, 1, 1000, 1001])
def test_get_of_boundary_sizes(flaky, size: int) -> None:
    make, root, local = flaky
    (root / "n.bin").write_bytes(b"x" * size)
    make()
    assert main("get", "/n.bin") == 0 and (local / "n.bin").read_bytes() == b"x" * size


def test_get_to_stdout_resumes_and_writes_once(flaky, capfdbinary) -> None:
    make, root, local = flaky
    data = os.urandom(5_000)
    (root / "n.bin").write_bytes(data)
    make(3_000)
    assert main("get", "/n.bin", "-") == 0
    assert capfdbinary.readouterr().out == data and list(local.iterdir()) == []


def test_get_keeps_a_links_target_and_a_files_mode(flaky) -> None:
    make, root, local = flaky
    (root / "n.bin").write_bytes(b"new")
    (local / "real").write_bytes(b"old")
    (local / "real").chmod(0o750)
    (local / "n.bin").symlink_to("real")
    make()
    assert main("get", "/n.bin") == 0
    assert (local / "n.bin").is_symlink() and (local / "real").read_bytes() == b"new"
    assert (local / "real").stat().st_mode & 0o777 == 0o750
    make()
    assert main("get", "/n.bin", "/dev/null") == 0 and Path("/dev/null").is_char_device()


def test_progress_is_on_stderr_and_only_when_asked(flaky, capsys) -> None:
    make, root, local = flaky
    (root / "n.bin").write_bytes(b"x" * 5_000)
    make()
    assert main("get", "/n.bin") == 0
    out = capsys.readouterr()
    assert out.out == out.err == ""
    make(3_000)
    assert main("--progress", "get", "/n.bin") == 0
    out = capsys.readouterr()
    assert out.out == "" and "reconnecting" in out.err and "100 %" in out.err
    (local / "up").write_bytes(b"y" * 2_000)
    make()
    assert main("--progress", "put", "up", "/up") == 0
    assert "100 %" in capsys.readouterr().err


def test_each_connection_ends_its_subscription(tmp_path: Path, monkeypatch) -> None:
    """Else a retry on a link that another program holds would talk to a server in the middle of the last read."""
    calls: list[str] = []

    class Ble:
        services = type("S", (), {"get_characteristic": staticmethod(lambda uuid: uuid)})()

        async def read_gatt_char(self, _char) -> bytes:
            return b"\x04"

        async def stop_notify(self, _char) -> None:
            calls.append("stop")

    @contextlib.asynccontextmanager
    async def link(*_args, **_kwargs):
        yield Ble()

    async def write_size(_char) -> int:
        return 20

    async def subscribe(_ble, _char, _callback) -> None:
        calls.append("start")

    monkeypatch.setitem(sys.modules, "ble_link",
                        SimpleNamespace(WatchLink=link, write_size=write_size, subscribe=subscribe))

    async def use() -> None:
        async with watch_fs.open_client(watch_fs.parse_args(["AA:BB:CC:DD:EE:FF", "ls"])):
            raise TimeoutError

    with pytest.raises(TimeoutError):
        asyncio.run(use())
    assert calls == ["start", "stop"]


@pytest.mark.parametrize("twice", [range(3, 4), range(5, 99), range(6, 7), range(2, 3)])
def test_get_stores_no_chunk_whose_notifications_came_twice(flaky, twice: range) -> None:
    """As while another program of this host is subscribed (client/README.md). Reply 1
    is the listing, 2 to 6 the chunks, so 6 is the last one."""
    make, root, local = flaky
    data = os.urandom(5_000)
    (root / "n.bin").write_bytes(data)
    link = make(twice)
    assert main("get", "/n.bin") == 0
    assert (local / "n.bin").read_bytes() == data and link.connections == 2


def test_get_starts_over_when_the_file_was_replaced_during_the_transfer(flaky, monkeypatch) -> None:
    make, root, local = flaky
    new = b"y" * 5_000
    (root / "n.bin").write_bytes(b"x" * 5_000)
    os.utime(root / "n.bin", (1, 1))
    make()
    add = watch_fs.Download.add

    def replace_then_add(self, data: bytes) -> None:
        if self.done == 1_000 and (root / "n.bin").read_bytes() != new:
            (root / "n.bin").write_bytes(new)
        add(self, data)

    monkeypatch.setattr(watch_fs.Download, "add", replace_then_add)
    assert main("get", "/n.bin") == 0
    assert (local / "n.bin").read_bytes() == new


def test_an_interrupted_get_says_nothing(flaky, monkeypatch, capsys) -> None:
    async def interrupted(_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(watch_fs, "connect_and_run", interrupted)
    assert main("get", "/n.bin") == 130 and capsys.readouterr().err == ""
