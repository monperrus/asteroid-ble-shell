"""The server's protocol tests (server/tests/fts/test_fts.py), run with this repo's client/fts.py.

Pytest collects the tests and fixtures imported here; conftest.py makes
`fts` resolve to client/fts.py, which test_client_is_this_repos checks.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

import fts
import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("fts_protocol_tests", ROOT / "server/tests/fts/test_fts.py")
_tests = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _tests
_spec.loader.exec_module(_tests)
from fts_protocol_tests import *  # noqa: E402,F403
from fts_protocol_tests import Link, adafruit  # noqa: E402,F401  (used by test_watch_fs, live_adafruit_interop)


def test_client_is_this_repos() -> None:
    assert Path(fts.__file__).resolve() == ROOT / "client" / "fts.py"
    assert _tests.fts is fts
    # The server's suite carries a copy of this client; they must not drift.
    assert (ROOT / "server/tests/fts/fts.py").read_bytes() == (ROOT / "client/fts.py").read_bytes()


class SlowLink:
    """A link like BlueZ's: send() returns once the bytes are queued, and they reach
    the server at `rate` bytes/s, as Write Commands over an MTU-23 connection do."""

    def __init__(self, model, max_write: int, rate: float, timeout: float) -> None:
        self.model = model
        self.rate = rate
        self.client = fts.Client(self.send, max_write, timeout=timeout)
        self._queue: list[bytes] = []
        self._task: asyncio.Task | None = None

    async def send(self, data: bytes) -> None:
        self._queue.append(data)
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._deliver())

    async def _deliver(self) -> None:
        while self._queue:
            data = self._queue.pop(0)
            await asyncio.sleep(len(data) / self.rate)
            self.model.feed(data)
            while self.model.notifications:
                self.client.on_notify(self.model.notifications.pop(0))


def test_write_waits_for_the_queued_bytes(tmp_path: Path, make_server) -> None:
    # 6 kB granted at once take 1.5 s to cross a 4 kB/s link: more than the 1 s timeout
    data = os.urandom(6000)
    link = SlowLink(make_server(tmp_path, notify_size=20, free_space=65536), 20, rate=4000, timeout=1)
    asyncio.run(link.client.write("/slow.bin", data))
    assert (tmp_path / "slow.bin").read_bytes() == data


def test_a_mute_watch_still_times_out() -> None:
    class Mute:
        notifications: list[bytes] = []

        def feed(self, data: bytes) -> None:
            pass

    link = SlowLink(Mute(), 20, rate=1e9, timeout=0.2)
    with pytest.raises(TimeoutError, match="within 0.42 s"):  # 0.2 s + 22 queued bytes at 100 B/s
        asyncio.run(link.client.write("/x", b"y"))
