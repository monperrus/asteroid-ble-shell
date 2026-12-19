# Asteroid BLE Shell

An Bluetooth Low Energy (BLE) terminal for AsteroidOS. It provides an interactive `ceres` shell when USB ADB and Wi-Fi
are unavailable.

This is a developer debugging facility. The watch owner must explicitly enable it
locally before a previously trusted host can connect.

The same daemon also serves files under `/home/ceres` over the Adafruit BLE
File Transfer protocol (service `0xFEBB`). File transfer needs no local
arming: any paired and trusted host has access, which is as powerful as the
shell (it can write `~/.profile` or user systemd units).

Tested on the Huawei Watch 2 (`sawfish`)

## Components

| Directory | Purpose |
| --- | --- |
| [`server/`](server/) | Git submodule: branch `ble-uart` of [monperrus/asteroid-btsyncd](https://github.com/monperrus/asteroid-btsyncd), a fork of [asteroid-btsyncd](https://github.com/AsteroidOS/asteroid-btsyncd): Nordic UART Service (NUS), access control, and a PTY running `/bin/sh -i` as `ceres`; Adafruit File Transfer (`fts_engine.cpp` protocol, `filetransferservice.cpp` GATT glue, host tests in `tests/fts/`). |
| [`client/`](client/) | `ble-uart.py`, the Linux/Bleak terminal client. Its default is an SSH-like raw-terminal REPL. |
| [`client/`](client/) | `watch-fs.py` and `fts.py`: file transfer client for the Adafruit BLE File Transfer protocol (service `0xFEBB`). |
| [`deploy/`](deploy/) | App bundles (`.aab`) and the watch-side atomic installer triggered by files uploaded over BLE (`watch-fs.py install`). |
| [`app/`](app/) | On-watch QML tile used to arm or disarm the service locally. |


### Fork branches

- `master`: upstream `AsteroidOS/asteroid-btsyncd` `master`, kept in sync.
- `file-transfer`: upstream `master` plus the file service only (shared notification support in
  `Characteristic`, then the service). It is the branch for an upstream pull request; change
  the file service there first.
- `ble-uart`: what runs on the watch: the BLE shell history rebased on upstream `master`, with
  `file-transfer` merged in. `server/` pins a commit of this branch.

Clone with `git clone --recurse-submodules`, or run `git submodule update --init` in an
existing checkout.

## Architecture

```text
watch UI -- Arm(15 min) --> btsyncd/NUS -- encrypted BLE --> ble-uart.py --> terminal
                                  |
                                  +-- PTY: /bin/sh -i as ceres
```

NUS is a byte stream. The client subscribes to TX notifications before sending
RX bytes; the server passes accepted bytes only to a PTY, never to `sh -c`.
The PTY starts at 80×24. Baseline NUS has no terminal-resize control channel,
so full-screen programs do not follow local terminal resizes.

## Quick start

### Deploy the daemon

Build [`server/`](server/) against the exact AsteroidOS/Qt ABI on the watch,
then deploy it through the normal AsteroidOS package workflow. The service must
run as `ceres`, never root. Keep a known working package or binary for rollback
before replacing the system service binary.

A full Yocto/IPK build is the supported deployment path. Do not commit local
binaries, SDK sysroots, downloaded IPKs, or native build outputs here.

### Install the watch control tile

With ADB connected for setup:

```sh
./app/deploy-adb.sh
```

The ADB scripts run remote commands through `./adb-sh`, not `adb shell`: the
watch's adbd (android-tools 5.1.1, no `shell_v2`) makes `adb shell` exit 0
even when the remote command fails, so `set -e` would not stop on it.

Open **BLE SHELL** in the launcher and tap the large centre dial until it says
**SHELL ARMED**. This enables a 15-minute access window.

From a shell already on the watch (adb or ssh), the same window is opened with
the control interface the tile uses, as `ceres` on its session bus; over adb,
which runs as root, prefix `runuser -u ceres --`:

```sh
env XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
  busctl --user call org.asteroidos.btsyncd /org/asteroidos/btsyncd/uart \
  org.asteroidos.BleUart1 Arm i 900   # seconds; Disarm to close it
```

Arm it before leaving USB or Wi-Fi, when BLE will be the only way in.

### Connect from Linux

```sh
python3 -m pip install bleak
python3 client/ble-uart.py --adapter hci0 43:43:A1:12:1F:AC
```

If `bluetoothctl list` shows no controller, the host adapter is probably
rfkill soft-blocked; see the non-root unblock recipe in
[`../bluetooth.md`](../bluetooth.md).

The default is an interactive shell REPL. Enter, Backspace, Ctrl-C, Ctrl-D and
ANSI terminal output are forwarded to the watch PTY. Press `Ctrl-]` locally to
disconnect. Use a paired watch address or advertised name; select another host
controller with `--adapter` if needed.

For a pipe or automated smoke test, use line mode explicitly:

```sh
printf 'uname -a\ndate\n' | python3 client/ble-uart.py --line-mode 43:43:A1:12:1F:AC
```

Line mode turns each LF or CRLF line ending into the CR a terminal Enter
sends; the watch shell loses every line after the first when fed bare LFs.
It exits only once the commands have finished (an end marker, up to
`--done-timeout`, 60 s), since ending the session kills the watch's shell.

Before reading any input, the client sends an empty command line and waits for
the shell's prompt (`--arm-timeout`, 5 s by default). The watch drops input
silently while BLE UART is disarmed, so a mute shell exits with status 1 and
`BLE UART: no answer from the watch shell ... not armed`.

## Security model

An arbitrary nearby BLE device cannot open the shell. A UART session requires:

1. Local arm by the watch owner, on the watch or from a shell already on it
   (adb, ssh), which can run commands anyway. It starts disabled after boot
   and has a bounded deadline; the UI uses 15 minutes.
2. BlueZ encrypted, authenticated GATT access: RX is
   `encrypt-authenticated-write`; TX is `encrypt-authenticated-notify`.
3. A peer that is already both paired and trusted on the watch.
4. TX notification subscription before RX input is accepted.
5. A single peer identity pinned for the active session.

Disarm and expiry destroy the PTY process group and close the arm window.
Disconnect and TX-notification stop also destroy the PTY, but leave the
owner-selected arm window open (15 minutes in the UI) so the trusted peer can
reconnect without another on-watch action. The daemon refuses to spawn a shell
when running as root or as a user other than `ceres`.

Treat every paired-and-trusted device as an administrator-capable terminal
while BLE UART is armed. Remove stale pairings and arm only when needed. The
pairing's MITM properties should be independently confirmed with an over-the-
air trace for each target image and controller.

## Operations and recovery

- NUS is registered at daemon startup, even while disabled; arming controls
  session access rather than GATT visibility.
- The app controls `org.asteroidos.btsyncd` on the `ceres` session bus, at
  `/org/asteroidos/btsyncd/uart`, interface `org.asteroidos.BleUart1`.
- The client deliberately avoids awaiting an explicit Bleak disconnect because
  of a BlueZ D-Bus race. Process exit releases the link and terminates the
  current PTY, while the explicit arm window remains reconnectable.
- If `bluetoothd` is stuck in uninterruptible kernel sleep, restarting its
  service cannot recover it. Reboot the watch over USB, wait for Bluetooth to
  power on, restart `asteroid-btsyncd`, then arm again.

## Pre-flight checks

Before relying on BLE alone, verify that the tile can arm/disarm; the host can
discover NUS; the client opens a `ceres` prompt; disconnect terminates a
long-running shell; and unpaired, untrusted, expired, or unsubscribed peers
cannot inject bytes.

## License

The daemon retains the upstream GPL-3.0-or-later license in
[`LICENSE`](LICENSE). 