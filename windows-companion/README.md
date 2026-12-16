# CrossDiTo Companion for Windows

Desktop counterpart of the Android companion app (`android-companion/`).
One window, three tabs:

| Tab | Link | What it does | Reader must be on |
| --- | --- | --- | --- |
| Reader | Bluetooth LE | Connect to `CrossDiTo-X4`, turn pages (Previous/Next buttons, arrow keys, global hotkeys), show link status, sync log, auto-send weather every N minutes | Home → Phone Companion, or a book open with Bluetooth Page Turn on |
| Weather | Bluetooth LE | Fetch weather from Open-Meteo (no API key), edit values, **Send to X4** | Home → Phone Companion |
| USB | USB cable (COM port) | Device status, browse the SD card, upload books, download, delete, new folder, screenshot | Home screen (screenshot works on any screen) |

Bluetooth uses the companion protocol in
[`docs/companion-protocol.md`](../docs/companion-protocol.md). USB uses the
serial file-transfer protocol in `src/network/UsbSerialFileTransfer.cpp`. No
firmware change is needed for either.

## Run from source

Needs [uv](https://docs.astral.sh/uv/) and a PC with Bluetooth LE.

```bat
cd windows-companion
uv run x4_companion.py
```

(or double-click `run.bat`). uv installs `bleak`, `pyserial`, `pillow` and
`pystray` from the script header.

## Build a single exe

```bat
windows-companion\build-exe.bat
```

Output: `windows-companion\dist\CrossDiTo-Companion.exe`. The
`Windows Companion` GitHub Actions workflow builds the same exe on every
push that touches `windows-companion/` and uploads it as an artifact.

## Tests

```bat
uv run --no-project --with pytest --with pillow pytest windows-companion/tests
```

The tests check the weather frame against the vector in the protocol doc
and run the USB client against a fake reader.

## Notes

- Bluetooth: the reader advertises only while the Phone Companion screen is
  open. If the scan can't find it, type the address shown on that screen into
  the Reader address box; it is saved in `%APPDATA%\CrossDiTo Companion\config.json`.
  When nothing matches, the log lists every device the scan saw. The reader
  takes one connection at a time, so a connected phone hides it from the PC.
- USB: close any serial monitor (PlatformIO, the web flasher) first; only one
  program can hold the COM port. File commands answer `ERR:not_on_home`
  unless the reader is on its Home screen.
- Page turning needs firmware built from this branch or later. On the reader,
  turn on Settings > Controls > Bluetooth Page Turn, open a book, then press
  Connect here. Use the Previous/Next buttons on the Reader tab, or the
  arrow and Page Up/Page Down keys while the Reader tab is showing.
- Global hotkeys: on the Reader tab, tick **Use global hotkeys** to turn pages
  from any app, even while this window is hidden. The defaults are
  `Ctrl+Alt+Right` (next) and `Ctrl+Alt+Left` (previous). Press **Record...**
  and then the keys, or type a shortcut such as `Ctrl+Shift+PageDown`,
  `F9` or `MediaNext`, then **Apply**. A shortcut needs Ctrl, Alt, Shift or
  Win unless it is a function, media or volume key. If another program
  already owns the shortcut, the status line says so; pick another one.
- Background: with **Keep running in the system tray** on (the default),
  closing the window hides it to the tray. Click the tray icon to show it
  again; right-click for Next page, Previous page and Quit.
- If the reader drops the link (for example older firmware restarts Bluetooth
  when a book opens), the app keeps trying to reconnect for about four
  minutes until you press Disconnect.
