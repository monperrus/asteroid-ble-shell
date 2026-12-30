# BLE UART client

`ble-uart.py` is an SSH-like terminal client for the Huawei Watch 2 BLE UART
shell. By default it opens the watch's interactive `ceres` shell in raw-terminal
mode: commands, prompt editing, Ctrl-C, Ctrl-D, ANSI colour, and interactive
programs go directly to its PTY. It uses Nordic UART Service (NUS), but the
watch must first be armed locally and the Linux host must already be paired and
trusted on both sides.

```sh
python3 -m pip install bleak
python3 client/ble-uart.py 43:43:A1:12:1F:AC
```

Pass a watch advertising name instead of an address to scan for it. With an
address and no `--adapter`, the watch is looked up on whichever adapter BlueZ
knows it (a re-plugged USB adapter can come back as `hci1`); `--adapter hci1`
forces one. The default REPL needs
a real terminal and puts it in raw mode; press **Ctrl-]** to disconnect locally.
`--line-mode` is intentionally the non-interactive option for pipes and simple
scripts. It sends LF-terminated lines as CR, like a terminal
Enter. At the end of stdin it sends an end-marker command
(`printf '%s%s\n' __BLEUART_DONE_ <token>`, shown in the output) and waits up to
`--done-timeout` seconds (60) for its output: ending the session stops the
watch's shell, so a command still running would be killed and its output lost.
When the marker does not come in time, the client exits with status 1;
`--done-timeout 0` restores the old behaviour (wait `--line-settle` only). Both modes exit with status 1 when the shell does not answer an initial
empty command line within `--arm-timeout` seconds: BLE UART is not armed. With
no answer after 2 s they first unsubscribe from TX, wait 2 s and probe again:
on a link kept up by another program, a session started right after the
previous one ended is otherwise attached to the watch's dying shell. They also exit
with status 1, naming what was lost, when a write stalls for 10 s or input lines are
still unsent after `--drain-timeout` seconds.

Each write uses the smaller of the negotiated payload size and the 512-byte
GATT attribute limit. With a 517-byte ATT MTU, BlueZ can advertise a 514-byte
write payload. The watch silently discards Write Commands over 512 bytes.
Write Commands carry no acknowledgement, so for scripted output use an
end marker or a checksum to verify the result.

This is deliberately close to an SSH shell, with one transport limitation:
baseline NUS has no terminal-resize/control channel, so full-screen programs
start at the watch PTY's fixed 80×24 size and will not follow local window
resizes.

The client subscribes to TX before transmitting any input.

## Sharing the link: `ble_link.py`

`ble-uart.py`, `watch-fs.py` and `../watch-agent` connect through
`ble_link.WatchLink`, so they work whether or not another program (such as
`watch-autolock`) already holds the watch's LE link, and leave it as they found
it. An address goes straight to BlueZ's device object, because a connected watch
does not advertise (a name needs a scan, so it only works while unconnected).
`InProgress` while another client connects (watch-autolock reconnecting can
take 10–20 s) is retried for up to 35 s. On exit, a link that existed before,
or that another client was opening, is kept: Bleak would otherwise send
`Device1.Disconnect`, which drops it for every client. So is a link that a
live program holds by registration: `watch-autolock` creates
`$XDG_RUNTIME_DIR/ble-link-holders/<ADDRESS>/<pid>` while it runs, because it
may lose the race to connect and still want the link. Any other link the tool
opened alone is closed, ignoring the
spurious `EOFError` this host's BlueZ can report while it goes down.

One program at a time may use a service that answers by notifications. With `StartNotify`, Bleak's default, BlueZ
delivers each notification once per subscribed program, to all of them: with two, both streams are garbled
(2026-12-30: 301 notifications doubled while a second program was subscribed for 10 s, none otherwise). So file service clients subscribe
with `ble_link.subscribe`: it uses `AcquireNotify`, which BlueZ grants to one program and takes back when that ends, even by
`kill -9`. The others get `ble_link.Busy` at once.

## File transfer: `watch-fs.py`

`watch-fs.py` reads and writes files over the [Adafruit BLE File Transfer
protocol](https://github.com/adafruit/Adafruit_CircuitPython_BLE_File_Transfer)
v4 (service `0xFEBB`), the protocol InfiniTime also uses. Remote `/` is
`/home/ceres`. The watch serves it from `server/src/filetransferservice.cpp`
to any paired and trusted host, without arming.

```sh
python3 client/watch-fs.py 43:43:A1:12:1F:AC ls /
python3 client/watch-fs.py 43:43:A1:12:1F:AC put song.mp3 /Music/ --verify
python3 client/watch-fs.py 43:43:A1:12:1F:AC get /sleep/2026-11-23.csv
python3 client/watch-fs.py 43:43:A1:12:1F:AC --json ls /sleep
```

Measured on the Huawei Watch 2 (512-byte writes, 2026-11-23, single runs): `put`
of 1 MiB took 38-63 s, `get` 41 s with the default 64 KiB read requests.
`tests/live_adafruit_interop.py ADDRESS` checks Adafruit's own client against a
live watch.

`install` packs and installs an app atomically (see `../deploy/README.md`):
`watch-fs.py ADDRESS install ../app-tabata --name Tabata --icon ios-flame-outline`.

`get` survives a broken link: it stores the bytes in `.NAME.SIZE-MTIME.part` beside the target, reconnects and
goes on from there, and replaces the target only when the file is complete. A chunk is stored only once the reply after it came in its place, which catches a garbled stream. It gives up after 5 connections in a row
without a new byte, and keeps the `.part`: the same command resumes it. SIZE and MTIME are those of the
file on the watch: when it changed, the transfer starts over, so a file that is still growing resumes only while it does not
grow. `put` does not resume. On a terminal, or with `--progress` (before the command), both show bytes, rate and time left on stderr;
for `put` these are the bytes handed to BlueZ, a little ahead of the watch.

Commands: `ls`, `get` (`-` for stdout), `put` (a trailing `/` keeps the
basename; `--verify` reads the file back and compares SHA-256), `rm`
(recursive), `mkdir` (with parents), `mv`. Only `ls`, `get -` and `--json`
print anything on success; exit status 1 means the watch refused (the status
code is in the `--json` error) or the link failed.

`fts.py` is the transport-independent protocol client. The protocol tests
live with the server, in `server/tests/fts/`: `fts_model.py` is the reference
server model that the watch's C++ engine (`server/src/fts_engine.cpp`) ports,
and every test runs against both, the C++ one built for the host with
ASan/UBSan, using a copy of this client and Adafruit's own (`vendor/`).
`tests/test_fts.py` here runs those same tests with this repo's `fts.py`, and
fails if the server's copy differs from it.
