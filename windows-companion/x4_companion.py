# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "bleak>=0.22",
#   "pyserial>=3.5",
#   "pillow>=10",
#   "pystray>=0.19; sys_platform == 'win32'",
# ]
# ///
"""CrossDiTo Companion for Windows.

Desktop counterpart of the Android companion app (android-companion/).

Two links to the X4 Pro:
  * Bluetooth LE (Phone Companion screen open on the reader): push weather,
    using the companion protocol in docs/companion-protocol.md.
  * USB cable (reader on the Home screen): device status, SD card file
    browser (list, upload, download, delete, new folder) and screenshots,
    using the USB serial protocol in src/network/UsbSerialFileTransfer.cpp.

Run:  uv run x4_companion.py
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Callable

APP_NAME = "CrossDiTo Companion for Windows"
APP_VERSION = "0.3.0"

# ---------------------------------------------------------------------------
# Companion protocol v1 (BLE) - mirror of android-companion CompanionProtocol.kt
# ---------------------------------------------------------------------------

PROTOCOL_VERSION = 1
TYPE_WEATHER = 0x01
TYPE_REMOTE_CONTROL = 0x06
REMOTE_NEXT_PAGE = 1
REMOTE_PREV_PAGE = 2
FRAME_HEADER_BYTES = 4
MAX_PAYLOAD_BYTES = 480
MAX_FRAME_BYTES = FRAME_HEADER_BYTES + MAX_PAYLOAD_BYTES
WEATHER_LOCATION_MAX_BYTES = 31
SAFE_CHUNK_SIZE = 20

DEVICE_NAME = "CrossDiTo-X4"
SERVICE_UUID = "c0de0001-5b1e-4c7d-8a9f-000000000001"
DATA_CHAR_UUID = "c0de0001-5b1e-4c7d-8a9f-000000000002"
STATUS_CHAR_UUID = "c0de0001-5b1e-4c7d-8a9f-000000000003"


class WeatherCondition(IntEnum):
    CLEAR = 0
    PARTLY_CLOUDY = 1
    CLOUDY = 2
    RAIN = 3
    HEAVY_RAIN = 4
    THUNDERSTORM = 5
    SNOW = 6
    FOG = 7
    UNKNOWN = 8


STATUS_ERRORS = {
    0: "no error",
    1: "incomplete frame",
    2: "unsupported protocol version",
    3: "unknown message type",
    4: "payload length too large",
    5: "payload failed validation",
    6: "frame too large",
}


@dataclass
class WeatherData:
    location: str
    temperature_deci_c: int
    feels_like_deci_c: int
    temp_min_deci_c: int
    temp_max_deci_c: int
    humidity: int
    condition: WeatherCondition = WeatherCondition.UNKNOWN
    wind_kph: int = 0
    timestamp: int = field(default_factory=lambda: int(time.time()))


def truncate_utf8(value: str, max_bytes: int) -> bytes:
    """Encode to UTF-8 and cut at most max_bytes without splitting a character."""
    raw = value.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    cut = max_bytes
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1  # step back off a continuation byte
    return raw[:cut]


def _i16(value: int) -> int:
    if not -32768 <= value <= 32767:
        raise ValueError(f"temperature out of range: {value}")
    return value


def encode_weather_payload(data: WeatherData) -> bytes:
    condition = WeatherCondition(int(data.condition))
    if not 0 <= data.humidity <= 100:
        raise ValueError(f"humidity out of range: {data.humidity}")
    location = truncate_utf8(data.location, WEATHER_LOCATION_MAX_BYTES)
    wind = max(0, min(255, int(data.wind_kph)))
    return (
        struct.pack(
            ">BhhhhBQB",
            int(condition),
            _i16(data.temperature_deci_c),
            _i16(data.feels_like_deci_c),
            _i16(data.temp_min_deci_c),
            _i16(data.temp_max_deci_c),
            data.humidity,
            data.timestamp & 0xFFFFFFFFFFFFFFFF,
            len(location),
        )
        + location
        + bytes([wind])
    )


def encode_frame(msg_type: int, payload: bytes) -> bytes:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload too large")
    return struct.pack(">BBH", PROTOCOL_VERSION, msg_type, len(payload)) + payload


def encode_weather_frame(data: WeatherData) -> bytes:
    return encode_frame(TYPE_WEATHER, encode_weather_payload(data))


def encode_remote_frame(command: int) -> bytes:
    """REMOTE_CONTROL frame: one command byte (1 = next page, 2 = previous page)."""
    if command not in (REMOTE_NEXT_PAGE, REMOTE_PREV_PAGE):
        raise ValueError(f"unknown remote command {command}")
    return encode_frame(TYPE_REMOTE_CONTROL, bytes([command]))


def chunk(frame: bytes, size: int = SAFE_CHUNK_SIZE) -> list[bytes]:
    if size <= 0:
        raise ValueError("chunk size must be positive")
    return [frame[i : i + size] for i in range(0, len(frame), size)]


_HEX12 = re.compile(r"[0-9A-F]{12}")


def normalize_ble_address(text: str | None) -> str | None:
    """Return a Bluetooth address as AA:BB:CC:DD:EE:FF, or None when empty or malformed.

    Accepts colons, dashes, spaces or no separators, in any case.
    """
    if not text:
        return None
    digits = re.sub(r"[\s:\-]", "", text).upper()
    if not _HEX12.fullmatch(digits):
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def describe_seen_devices(seen: list[tuple[str, str | None, int | None]], limit: int = 15) -> str:
    """Format (address, name, rssi) tuples, strongest first, for the log."""
    if not seen:
        return "Scan saw no Bluetooth LE devices at all. Check that Bluetooth is on in Windows."
    ordered = sorted(seen, key=lambda d: d[2] if d[2] is not None else -999, reverse=True)
    lines = [f"Scan saw {len(seen)} device(s), none named {DEVICE_NAME}:"]
    for address, name, rssi in ordered[:limit]:
        rssi_text = f"{rssi} dBm" if rssi is not None else "? dBm"
        lines.append(f"  {address}  {name or '(no name)'}  {rssi_text}")
    if len(ordered) > limit:
        lines.append(f"  ... and {len(ordered) - limit} more")
    return "\n".join(lines)


def decode_status(value: bytes) -> tuple[int, bool, int]:
    """Return (protocol version, phone connected, last error code)."""
    if len(value) < 3:
        raise ValueError("STATUS value too short")
    return value[0], value[1] == 1, value[2]


# ---------------------------------------------------------------------------
# Weather (Open-Meteo, no API key) - mirror of OpenMeteoWeatherProvider.kt
# ---------------------------------------------------------------------------


def wmo_to_condition(code: int) -> WeatherCondition:
    if code == 0:
        return WeatherCondition.CLEAR
    if code in (1, 2):
        return WeatherCondition.PARTLY_CLOUDY
    if code == 3:
        return WeatherCondition.CLOUDY
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
        return WeatherCondition.RAIN
    if code in (95, 96, 99):
        return WeatherCondition.THUNDERSTORM
    if code in (71, 73, 75, 77, 85, 86):
        return WeatherCondition.SNOW
    if code in (45, 48):
        return WeatherCondition.FOG
    return WeatherCondition.UNKNOWN


def _http_get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "crossdito-companion-windows"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_weather(city: str, http_get: Callable[[str], dict] = _http_get_json) -> WeatherData:
    query = city.strip()
    if not query:
        raise ValueError("Enter a city name first")
    geo = http_get(
        "https://geocoding-api.open-meteo.com/v1/search?name="
        + urllib.parse.quote(query)
        + "&count=1&language=en&format=json"
    )
    results = geo.get("results") or []
    if not results:
        raise ValueError(f'City "{query}" not found')
    place = results[0]
    forecast = http_get(
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={place['latitude']}&longitude={place['longitude']}"
        "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code"
        "&daily=temperature_2m_max,temperature_2m_min&timezone=auto&forecast_days=1"
    )
    current = forecast["current"]
    daily = forecast["daily"]
    return WeatherData(
        location=place.get("name", query),
        temperature_deci_c=round(current["temperature_2m"] * 10),
        feels_like_deci_c=round(current["apparent_temperature"] * 10),
        temp_min_deci_c=round(daily["temperature_2m_min"][0] * 10),
        temp_max_deci_c=round(daily["temperature_2m_max"][0] * 10),
        humidity=max(0, min(100, int(current.get("relative_humidity_2m", 0)))),
        condition=wmo_to_condition(int(current.get("weather_code", -1))),
        wind_kph=max(0, min(255, round(current.get("wind_speed_10m", 0.0)))),
        timestamp=int(time.time()),
    )


# ---------------------------------------------------------------------------
# BLE client (bleak, runs its own asyncio loop on a worker thread)
# ---------------------------------------------------------------------------


RECONNECT_ATTEMPTS = 20
RECONNECT_DELAY_S = 3.0


class BleLink:
    """Thread-safe wrapper: call from the UI thread, callbacks arrive on the worker thread."""

    def __init__(self, on_state: Callable[[str, str], None]):
        self._on_state = on_state
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._client = None
        self.address: str | None = None
        # True from a successful connect until the user presses Disconnect;
        # while set, a dropped link is retried (e.g. the reader restarts
        # Bluetooth when a book opens).
        self._want_connected = False
        self._reconnecting = False

    def _submit(self, coro, done: Callable[[bool, str], None] | None = None):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _finish(f):
            if done is None:
                return
            try:
                done(True, f.result() or "")
            except Exception as exc:  # report every failure to the UI
                done(False, str(exc) or exc.__class__.__name__)

        fut.add_done_callback(_finish)

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    def connect(self, saved_address: str | None, done: Callable[[bool, str], None]):
        self._submit(self._connect(saved_address), done)

    def disconnect(self, done: Callable[[bool, str], None] | None = None):
        self._want_connected = False
        self._submit(self._disconnect(), done)

    def send_weather(self, data: WeatherData, done: Callable[[bool, str], None]):
        self._submit(self._send(encode_weather_frame(data)), done)

    def send_page_turn(self, command: int, done: Callable[[bool, str], None]):
        self._submit(self._send(encode_remote_frame(command)), done)

    async def _connect(self, saved_address: str | None) -> str:
        from bleak import BleakClient, BleakScanner

        await self._disconnect()
        self._on_state("scanning", f"Scanning for {DEVICE_NAME}...")

        wanted = normalize_ble_address(saved_address)

        def match(device, adv) -> bool:
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            return (
                device.name == DEVICE_NAME
                or adv.local_name == DEVICE_NAME
                or SERVICE_UUID in uuids
                or (wanted is not None and (device.address or "").upper() == wanted)
            )

        found = await BleakScanner.discover(timeout=10.0, return_adv=True)
        target = None
        seen: list[tuple[str, str | None, int | None]] = []
        for device, adv in found.values():
            seen.append((device.address, adv.local_name or device.name, adv.rssi))
            if target is None and match(device, adv):
                target = device
        if target is None:
            self._on_state("scan-report", describe_seen_devices(seen))
        if target is None and wanted:
            # The reader advertises only while its Phone Companion screen is open, or
            # while a book is open with Bluetooth Page Turn on; the typed address still
            # helps when Windows misses the name in the advertisement.
            self._on_state("connecting", f"Scan did not find {DEVICE_NAME}, trying address {wanted}...")
            target = wanted
        if target is None:
            raise RuntimeError(
                f"{DEVICE_NAME} not found. Open Home > Phone Companion on the reader, type the address it "
                "shows into the Reader address box, and make sure your phone is not connected to it."
            )

        address = target if isinstance(target, str) else target.address
        self._on_state("connecting", f"Connecting to {address}...")
        client = BleakClient(target, disconnected_callback=self._on_disconnected)
        await client.connect(timeout=15.0)
        self._client = client
        self.address = address

        try:
            await client.start_notify(STATUS_CHAR_UUID, self._on_status)
        except Exception as exc:  # notify is optional; reads still work
            self._on_state("ready", f"Status notifications unavailable: {exc}")
        status = await client.read_gatt_char(STATUS_CHAR_UUID)
        version, _, err = decode_status(bytes(status))
        if version != PROTOCOL_VERSION:
            await self._disconnect()
            raise RuntimeError(f"Reader speaks protocol v{version}, this app speaks v{PROTOCOL_VERSION}")
        self._want_connected = True
        self._on_state("ready", f"Connected to {DEVICE_NAME} ({address}), last error: {STATUS_ERRORS.get(err, err)}")
        return address

    async def _disconnect(self) -> str:
        client, self._client = self._client, None
        if client is not None and client.is_connected:
            await client.disconnect()
        return "Disconnected"

    async def _send(self, frame: bytes) -> str:
        client = self._client
        if client is None or not client.is_connected:
            raise RuntimeError("Not connected to the reader")
        mtu = getattr(client, "mtu_size", 23) or 23
        size = max(SAFE_CHUNK_SIZE, min(mtu - 3, MAX_FRAME_BYTES))
        for part in chunk(frame, size):
            await client.write_gatt_char(DATA_CHAR_UUID, part, response=False)
        return f"Sent {len(frame)} bytes"

    def _on_disconnected(self, _client):
        self._client = None
        if self._want_connected and self.address and not self._reconnecting:
            self._on_state("disconnected", "Reader disconnected, reconnecting...")
            asyncio.run_coroutine_threadsafe(self._reconnect(self.address), self._loop)
        else:
            self._on_state("disconnected", "Reader disconnected")

    async def _reconnect(self, address: str) -> None:
        """Retry a dropped link until it is back, the user disconnects, or time runs out."""
        self._reconnecting = True
        try:
            for attempt in range(1, RECONNECT_ATTEMPTS + 1):
                await asyncio.sleep(RECONNECT_DELAY_S)
                if not self._want_connected or self.connected:
                    return
                self._on_state("connecting", f"Reconnecting to the reader (try {attempt}/{RECONNECT_ATTEMPTS})...")
                try:
                    await self._connect(address)
                    return
                except Exception as exc:  # keep trying; report only the last failure
                    last_error = str(exc) or exc.__class__.__name__
            self._want_connected = False
            self._on_state("error", f"Could not reconnect to the reader: {last_error}")
        finally:
            self._reconnecting = False

    def _on_status(self, _char, value: bytearray):
        try:
            _, connected, err = decode_status(bytes(value))
        except ValueError:
            return
        if err:
            self._on_state("error", f"Reader rejected data: {STATUS_ERRORS.get(err, err)}")
        elif connected:
            self._on_state("ready", "Reader status OK")


# ---------------------------------------------------------------------------
# USB serial client - host side of src/network/UsbSerialFileTransfer.cpp
# ---------------------------------------------------------------------------

CMD_MAGIC = b"CMND"
ACK = 0x06
USB_CHUNK = 256
ESPRESSIF_VID = 0x303A


class UsbError(RuntimeError):
    pass


@dataclass
class RemoteEntry:
    name: str
    is_dir: bool
    size: int = 0


class _Rx:
    """Buffered reader over a pyserial-like port. Log lines share the wire, so
    responses are picked out of the stream by their prefix."""

    def __init__(self, port):
        self.port = port
        self.buf = bytearray()

    def _fill(self, deadline: float) -> None:
        waiting = getattr(self.port, "in_waiting", 0) or 1
        data = self.port.read(max(1, waiting))
        if data:
            self.buf += data
        elif time.monotonic() > deadline:
            raise UsbError("Timed out waiting for the reader")

    def clear(self) -> None:
        self.buf.clear()
        reset = getattr(self.port, "reset_input_buffer", None)
        if reset:
            reset()

    def read_line(self, deadline: float) -> str:
        while True:
            idx = self.buf.find(b"\n")
            if idx >= 0:
                raw = bytes(self.buf[:idx])
                del self.buf[: idx + 1]
                return raw.replace(b"\x06", b"").decode("utf-8", "replace").strip("\r")
            self._fill(deadline)

    def read_exact(self, n: int, deadline: float) -> bytes:
        while len(self.buf) < n:
            self._fill(deadline)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def wait_ack(self, deadline: float) -> None:
        """Wait for the 0x06 ACK byte; an ERR line before it fails the transfer."""
        while True:
            idx = self.buf.find(bytes([ACK]))
            nl = self.buf.find(b"\n")
            if idx >= 0 and (nl < 0 or idx < nl):
                del self.buf[: idx + 1]
                return
            if nl >= 0:
                line = self.read_line(deadline)
                if line.startswith("ERR:"):
                    raise UsbError(line)
                continue  # BUSY:/log lines
            self._fill(deadline)

    def wait_response(self, prefixes: tuple[str, ...], deadline: float) -> str:
        while True:
            line = self.read_line(deadline)
            if line.startswith("ERR:"):
                raise UsbError(line)
            if line.startswith(prefixes):
                return line


class UsbLink:
    def __init__(self, port):
        self.port = port
        self.rx = _Rx(port)
        self.lock = threading.Lock()

    @classmethod
    def open(cls, device: str) -> "UsbLink":
        import serial

        return cls(serial.Serial(device, 115200, timeout=0.2, write_timeout=5))

    @staticmethod
    def list_ports() -> list[tuple[str, str]]:
        from serial.tools import list_ports

        ports = []
        for p in list_ports.comports():
            label = p.description or p.device
            if p.vid == ESPRESSIF_VID:
                label = f"{label} (Espressif)"
            ports.append((p.device, f"{p.device} - {label}"))
        ports.sort(key=lambda item: 0 if "Espressif" in item[1] else 1)
        return ports

    def close(self) -> None:
        try:
            self.port.close()
        except Exception:
            pass

    @staticmethod
    def _path(path: str) -> bytes:
        raw = path.encode("utf-8")
        if not raw or len(raw) >= 256:
            raise UsbError("Path must be 1-255 bytes")
        return struct.pack("<H", len(raw)) + raw

    def _cmd(self, sub: str, *payload: bytes) -> None:
        self.rx.clear()
        self.port.write(CMD_MAGIC + sub.encode("ascii") + b"".join(payload))
        flush = getattr(self.port, "flush", None)
        if flush:
            flush()

    def status(self) -> dict[str, str]:
        with self.lock:
            self._cmd("S")
            line = self.rx.wait_response(("STATUS:",), time.monotonic() + 3)
        fields = {}
        for part in line[len("STATUS:") :].split(","):
            key, _, value = part.partition("=")
            fields[key] = value
        return fields

    def list_dir(self, path: str) -> list[RemoteEntry]:
        with self.lock:
            self._cmd("A", self._path(path))
            deadline = time.monotonic() + 10
            self.rx.wait_response(("DIR:",), deadline)
            entries = []
            while True:
                line = self.rx.read_line(deadline)
                if line == "END":
                    break
                if line.startswith("ERR:"):
                    raise UsbError(line)
                if line.startswith("d|"):
                    entries.append(RemoteEntry(line[2:], True))
                elif line.startswith("f|"):
                    parts = line.split("|")
                    size = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                    entries.append(RemoteEntry(parts[1], False, size))
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries

    def mkdir(self, path: str) -> None:
        with self.lock:
            self._cmd("K", self._path(path))
            self.rx.wait_response(("OK",), time.monotonic() + 5)

    def remove(self, path: str) -> None:
        with self.lock:
            self._cmd("R", self._path(path))
            self.rx.wait_response(("OK",), time.monotonic() + 30)

    def rename(self, src: str, dst: str) -> None:
        with self.lock:
            self._cmd("N", self._path(src), self._path(dst))
            self.rx.wait_response(("OK",), time.monotonic() + 10)

    def upload(self, data: bytes, path: str, progress: Callable[[int, int], None] | None = None) -> None:
        with self.lock:
            self._cmd("W", self._path(path), struct.pack("<I", len(data)))
            self.rx.wait_response(("READY",), time.monotonic() + 5)
            sent = 0
            for i in range(0, len(data), USB_CHUNK):
                part = data[i : i + USB_CHUNK]
                self.port.write(part)
                sent += len(part)
                # The reader ACKs every chunk, and once more after the final
                # chunk when the file is flushed to SD.
                self.rx.wait_ack(time.monotonic() + 50)
                if progress:
                    progress(sent, len(data))
            self.port.write(struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF))
            self.rx.wait_response(("OK",), time.monotonic() + 30)

    def download(self, path: str, progress: Callable[[int, int], None] | None = None) -> bytes:
        with self.lock:
            self._cmd("T", self._path(path))
            self.rx.wait_response(("READY",), time.monotonic() + 5)
            deadline = time.monotonic() + 10
            (size,) = struct.unpack("<I", self.rx.read_exact(4, deadline))
            out = bytearray()
            while len(out) < size:
                want = min(4096, size - len(out))
                out += self.rx.read_exact(want, time.monotonic() + 30)
                if progress:
                    progress(len(out), size)
            (crc,) = struct.unpack("<I", self.rx.read_exact(4, time.monotonic() + 10))
        if zlib.crc32(out) & 0xFFFFFFFF != crc:
            raise UsbError("Checksum mismatch, download corrupted")
        return bytes(out)

    def screenshot(self) -> bytes:
        """Raw 1-bit frame buffer of the current screen."""
        with self.lock:
            self.rx.clear()
            self.port.write(b"CMD:SCREENSHOT\n")
            line = self.rx.wait_response(("SCREENSHOT_START:",), time.monotonic() + 5)
            size = int(line.split(":", 1)[1])
            return self.rx.read_exact(size, time.monotonic() + 30)


def screenshot_to_image(raw: bytes):
    """Panel buffer is 800x480 landscape, 1 bit per pixel; the reader is held portrait."""
    from PIL import Image

    width, height = 800, 480
    if len(raw) != width * height // 8:
        raise ValueError(f"Unexpected screenshot size {len(raw)} bytes")
    return Image.frombytes("1", (width, height), raw).transpose(Image.Transpose.ROTATE_270)


def remote_join(folder: str, name: str) -> str:
    return (folder.rstrip("/") + "/" + name) if folder not in ("", "/") else "/" + name


# ---------------------------------------------------------------------------
# Global hotkeys (Win32 RegisterHotKey) and tray icon
# ---------------------------------------------------------------------------

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HOTKEY_NEXT_ID = 1
HOTKEY_PREV_ID = 2
DEFAULT_HOTKEY_NEXT = "Ctrl+Alt+Right"
DEFAULT_HOTKEY_PREV = "Ctrl+Alt+Left"

# Canonical modifier names in display order, with their RegisterHotKey flags.
HOTKEY_MODIFIERS: list[tuple[str, int]] = [
    ("Ctrl", MOD_CONTROL),
    ("Alt", MOD_ALT),
    ("Shift", MOD_SHIFT),
    ("Win", MOD_WIN),
]
_MODIFIER_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "windows": "Win",
    "super": "Win",
}


def _build_hotkey_keys() -> dict[str, int]:
    keys: dict[str, int] = {}
    for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
        keys[c] = ord(c)
    for n in range(1, 25):
        keys[f"F{n}"] = 0x6F + n
    for n in range(10):
        keys[f"Numpad{n}"] = 0x60 + n
    keys.update(
        {
            "Space": 0x20,
            "PageUp": 0x21,
            "PageDown": 0x22,
            "End": 0x23,
            "Home": 0x24,
            "Left": 0x25,
            "Up": 0x26,
            "Right": 0x27,
            "Down": 0x28,
            "Insert": 0x2D,
            "Delete": 0x2E,
            "Enter": 0x0D,
            "BrowserBack": 0xA6,
            "BrowserForward": 0xA7,
            "VolumeDown": 0xAE,
            "VolumeUp": 0xAF,
            "MediaNext": 0xB0,
            "MediaPrev": 0xB1,
            "MediaPlayPause": 0xB3,
        }
    )
    return keys


HOTKEY_KEYS = _build_hotkey_keys()
_HOTKEY_KEYS_LOWER = {name.lower(): name for name in HOTKEY_KEYS}
# Keys that are safe to grab without a modifier: nobody types with them.
_BARE_KEY_OK = {name for name in HOTKEY_KEYS if re.fullmatch(r"F\d+", name)} | {
    "BrowserBack",
    "BrowserForward",
    "VolumeDown",
    "VolumeUp",
    "MediaNext",
    "MediaPrev",
    "MediaPlayPause",
}

# tkinter keysym -> hotkey key name, for recording a shortcut in the app.
_KEYSYM_NAMES = {
    "Prior": "PageUp",
    "Next": "PageDown",
    "space": "Space",
    "Return": "Enter",
    "KP_Enter": "Enter",
    "XF86AudioNext": "MediaNext",
    "XF86AudioPrev": "MediaPrev",
    "XF86AudioPlay": "MediaPlayPause",
    "XF86AudioLowerVolume": "VolumeDown",
    "XF86AudioRaiseVolume": "VolumeUp",
    "XF86Back": "BrowserBack",
    "XF86Forward": "BrowserForward",
}
MODIFIER_KEYSYMS = {
    "Control_L": "Ctrl",
    "Control_R": "Ctrl",
    "Alt_L": "Alt",
    "Alt_R": "Alt",
    "Shift_L": "Shift",
    "Shift_R": "Shift",
    "Win_L": "Win",
    "Win_R": "Win",
    "Super_L": "Win",
    "Super_R": "Win",
}


@dataclass(frozen=True)
class Hotkey:
    modifiers: int
    vk: int
    text: str


def format_hotkey(modifier_names: set[str] | list[str], key: str) -> str:
    names = set(modifier_names)
    parts = [name for name, _flag in HOTKEY_MODIFIERS if name in names]
    return "+".join(parts + [key])


def parse_hotkey(text: str) -> Hotkey:
    """Parse "Ctrl+Alt+Right" into RegisterHotKey arguments.

    Raises ValueError with a user-facing message when the text is not usable.
    """
    parts = [p.strip() for p in text.replace(" ", "").split("+")]
    if not text.strip() or any(not p for p in parts):
        raise ValueError("Type a shortcut like Ctrl+Alt+Right")
    modifiers: set[str] = set()
    key: str | None = None
    for part in parts:
        mod = _MODIFIER_ALIASES.get(part.lower())
        if mod is not None:
            modifiers.add(mod)
            continue
        name = _HOTKEY_KEYS_LOWER.get(part.lower())
        if name is None:
            raise ValueError(f"Unknown key: {part}")
        if key is not None:
            raise ValueError("Use one key plus Ctrl, Alt, Shift or Win")
        key = name
    if key is None:
        raise ValueError("Add a key after the modifiers, like Ctrl+Alt+Right")
    if not modifiers and key not in _BARE_KEY_OK:
        raise ValueError(f"{key} alone would block normal typing; add Ctrl, Alt, Shift or Win")
    flags = 0
    for name, flag in HOTKEY_MODIFIERS:
        if name in modifiers:
            flags |= flag
    return Hotkey(flags, HOTKEY_KEYS[key], format_hotkey(modifiers, key))


def keysym_to_key_name(keysym: str) -> str | None:
    """Map a tkinter keysym to a hotkey key name, or None when unsupported."""
    if keysym in _KEYSYM_NAMES:
        return _KEYSYM_NAMES[keysym]
    if len(keysym) == 1 and keysym.isascii() and keysym.isalnum():
        return keysym.upper()
    if keysym.startswith("KP_") and keysym[3:].isdigit():
        return f"Numpad{keysym[3:]}"
    return _HOTKEY_KEYS_LOWER.get(keysym.lower())


class GlobalHotkeys:
    """Registers system-wide hotkeys on a thread with its own message loop.

    Windows only. Callbacks run on that thread; hop to the UI with on_ui().
    """

    def __init__(self, on_hotkey: Callable[[int], None]):
        self._on_hotkey = on_hotkey
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._queue_ready = threading.Event()

    @staticmethod
    def supported() -> bool:
        return sys.platform == "win32"

    def start(self, bindings: dict[int, Hotkey], report: Callable[[list[int]], None]) -> None:
        """(Re)register bindings. report() gets the ids Windows refused."""
        self.stop()
        if not self.supported() or not bindings:
            report([])
            return
        self._queue_ready.clear()
        self._thread = threading.Thread(target=self._run, args=(dict(bindings), report), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        # Wait until the thread has a message queue, or WM_QUIT would be lost.
        self._queue_ready.wait(timeout=2)
        if self._thread_id:
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        thread.join(timeout=2)
        self._thread = None
        self._thread_id = 0

    def _run(self, bindings: dict[int, Hotkey], report: Callable[[list[int]], None]) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

        msg = wintypes.MSG()
        # Create this thread's message queue before anyone posts WM_QUIT to it.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        self._queue_ready.set()

        registered: list[int] = []
        refused: list[int] = []
        for hotkey_id, hotkey in bindings.items():
            if user32.RegisterHotKey(None, hotkey_id, hotkey.modifiers | MOD_NOREPEAT, hotkey.vk):
                registered.append(hotkey_id)
            else:
                refused.append(hotkey_id)
        report(refused)
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    self._on_hotkey(int(msg.wParam))
        finally:
            for hotkey_id in registered:
                user32.UnregisterHotKey(None, hotkey_id)


def make_tray_image():
    """A small page-turn glyph for the tray icon."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((10, 4, 54, 60), radius=6, fill=(250, 250, 250, 255), outline=(30, 30, 30, 255), width=4)
    for y in (18, 28, 38):
        draw.line((18, y, 46, y), fill=(60, 60, 60, 255), width=3)
    draw.polygon([(30, 46), (44, 46), (44, 40), (54, 50), (44, 60), (44, 54), (30, 54)], fill=(20, 110, 200, 255))
    return img


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def config_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    return Path(base) / "CrossDiTo Companion" / "config.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    path = config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
    except OSError:
        pass


def parse_number(text: str) -> float:
    """Accept decimal commas, as the Android app does."""
    return float(text.strip().replace(",", "."))


# ---------------------------------------------------------------------------
# GUI (tkinter, standard library)
# ---------------------------------------------------------------------------


def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    cfg = load_config()
    ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()

    def on_ui(fn: Callable[[], None]) -> None:
        ui_queue.put(fn)

    root = tk.Tk()
    root.title(f"{APP_NAME} v{APP_VERSION}")
    root.geometry("720x720")
    root.minsize(600, 560)

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=8, pady=8)

    # ---- Reader (BLE connection) tab ----
    reader = ttk.Frame(notebook, padding=10)
    notebook.add(reader, text="Reader")

    status_var = tk.StringVar(value="Disconnected")
    address_var = tk.StringVar(value=cfg.get("ble_address") or "")
    auto_var = tk.BooleanVar(value=bool(cfg.get("auto_send", False)))
    interval_var = tk.StringVar(value=str(cfg.get("auto_minutes", 1)))

    ttk.Label(
        reader,
        text="Bluetooth: open Home > Phone Companion on the reader, or open a book with "
        "Settings > Controls > Bluetooth Page Turn on",
    ).pack(anchor="w")
    ttk.Label(reader, textvariable=status_var, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(6, 0))
    address_row = ttk.Frame(reader)
    address_row.pack(anchor="w", pady=(6, 0))
    ttk.Label(address_row, text="Reader address (optional):").pack(side="left")
    ttk.Entry(address_row, textvariable=address_var, width=20).pack(side="left", padx=6)
    ttk.Label(
        reader,
        text="Copy the address from the reader's Phone Companion screen if the scan can't find it. "
        "The reader takes one connection at a time, so turn off Bluetooth on your phone first.",
        wraplength=560,
    ).pack(anchor="w")
    connect_btn = ttk.Button(reader, text="Connect")
    connect_btn.pack(anchor="w", pady=8)

    page_row = ttk.Frame(reader)
    page_row.pack(anchor="w", fill="x", pady=(0, 8))
    prev_btn = ttk.Button(page_row, text="\u25c0 Previous page", command=lambda: page_turn(REMOTE_PREV_PAGE))
    prev_btn.pack(side="left")
    next_btn = ttk.Button(page_row, text="Next page \u25b6", command=lambda: page_turn(REMOTE_NEXT_PAGE))
    next_btn.pack(side="left", padx=4)
    ttk.Label(page_row, text="Keys: \u2190/\u2192 or Page Up/Page Down").pack(side="left", padx=8)

    hotkeys_box = ttk.LabelFrame(reader, text="Global hotkeys (work while the app is in the background)", padding=8)
    hotkeys_box.pack(anchor="w", fill="x", pady=(0, 8))
    hotkeys_on_var = tk.BooleanVar(value=bool(cfg.get("hotkeys_enabled", False)))
    hotkey_next_var = tk.StringVar(value=cfg.get("hotkey_next") or DEFAULT_HOTKEY_NEXT)
    hotkey_prev_var = tk.StringVar(value=cfg.get("hotkey_prev") or DEFAULT_HOTKEY_PREV)
    tray_var = tk.BooleanVar(value=bool(cfg.get("keep_in_tray", True)))
    hotkey_status = tk.StringVar(value="")
    hotkeys_top = ttk.Frame(hotkeys_box)
    hotkeys_top.pack(anchor="w", fill="x")
    ttk.Checkbutton(hotkeys_top, text="Use global hotkeys", variable=hotkeys_on_var).pack(side="left")
    apply_hotkeys_btn = ttk.Button(hotkeys_top, text="Apply")
    apply_hotkeys_btn.pack(side="left", padx=8)
    hotkey_rows = ttk.Frame(hotkeys_box)
    hotkey_rows.pack(anchor="w", fill="x", pady=(4, 0))
    record_buttons: dict[int, ttk.Button] = {}
    for r, (hotkey_id, text, var) in enumerate(
        (
            (HOTKEY_NEXT_ID, "Next page:", hotkey_next_var),
            (HOTKEY_PREV_ID, "Previous page:", hotkey_prev_var),
        )
    ):
        ttk.Label(hotkey_rows, text=text).grid(row=r, column=0, sticky="w", pady=2)
        ttk.Entry(hotkey_rows, textvariable=var, width=24).grid(row=r, column=1, sticky="w", padx=6, pady=2)
        btn = ttk.Button(hotkey_rows, text="Record...")
        btn.grid(row=r, column=2, sticky="w", pady=2)
        record_buttons[hotkey_id] = btn
    ttk.Label(hotkeys_box, textvariable=hotkey_status, foreground="#555", wraplength=600).pack(anchor="w", pady=(4, 0))
    tray_check = ttk.Checkbutton(
        hotkeys_box, text="Keep running in the system tray when the window is closed", variable=tray_var
    )
    tray_check.pack(anchor="w", pady=(4, 0))

    auto_row = ttk.Frame(reader)
    auto_row.pack(anchor="w", fill="x")
    ttk.Checkbutton(auto_row, text="Auto-send weather every", variable=auto_var).pack(side="left")
    ttk.Spinbox(auto_row, from_=1, to=120, width=4, textvariable=interval_var).pack(side="left", padx=4)
    ttk.Label(auto_row, text="minutes (fetches the city on the Weather tab)").pack(side="left")

    ttk.Label(reader, text="Sync log").pack(anchor="w", pady=(10, 0))
    log_box = tk.Text(reader, height=10, state="disabled", wrap="word")
    log_box.pack(fill="both", expand=True)

    def log(message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        log_box.configure(state="normal")
        log_box.insert("end", f"[{stamp}] {message}\n")
        log_box.see("end")
        log_box.configure(state="disabled")

    def on_ble_state(state: str, message: str) -> None:
        def apply():
            status_var.set(message.splitlines()[0] if message else message)
            connect_btn.configure(text="Disconnect" if ble.connected else "Connect")
            if state in ("ready", "disconnected", "error", "scan-report"):
                log(message)

        on_ui(apply)

    ble = BleLink(on_ble_state)

    def on_connect() -> None:
        if ble.connected:
            ble.disconnect(lambda ok, msg: on_ui(lambda: on_ble_state("disconnected", msg)))
            return
        typed = address_var.get().strip()
        address = normalize_ble_address(typed)
        if typed and address is None:
            status_var.set("Reader address should look like AA:BB:CC:DD:EE:FF")
            return
        connect_btn.configure(state="disabled")

        def done(ok: bool, msg: str) -> None:
            def apply():
                connect_btn.configure(state="normal")
                if ok:
                    cfg["ble_address"] = msg
                    save_config(cfg)
                    address_var.set(msg)
                else:
                    status_var.set(f"Connect failed: {msg}")
                    log(f"Connect failed: {msg}")
                connect_btn.configure(text="Disconnect" if ble.connected else "Connect")

            on_ui(apply)

        ble.connect(address, done)

    connect_btn.configure(command=on_connect)

    def page_turn(command: int, from_hotkey: bool = False) -> None:
        if not ble.connected:
            status_var.set("Connect to the reader first")
            if from_hotkey:
                log("Hotkey pressed, but the reader is not connected")
                tray_notify("Not connected to the reader. Open the app and press Connect.")
            return
        label = "Next page" if command == REMOTE_NEXT_PAGE else "Previous page"

        def done(ok: bool, msg: str) -> None:
            if not ok:
                on_ui(lambda: log(f"{label} failed: {msg}"))

        ble.send_page_turn(command, done)

    def on_page_key(event, command: int):
        # Keys type text in the Weather and USB fields, so only turn pages when
        # the Reader tab is showing and no text field has focus.
        if notebook.index(notebook.select()) != 0:
            return None
        if isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Text, ttk.Spinbox, ttk.Combobox)):
            return None
        page_turn(command)
        return "break"

    for key in ("<Right>", "<Next>"):
        root.bind(key, lambda e: on_page_key(e, REMOTE_NEXT_PAGE))
    for key in ("<Left>", "<Prior>"):
        root.bind(key, lambda e: on_page_key(e, REMOTE_PREV_PAGE))

    # ---- global hotkeys ----
    hotkey_commands = {HOTKEY_NEXT_ID: REMOTE_NEXT_PAGE, HOTKEY_PREV_ID: REMOTE_PREV_PAGE}
    hotkey_vars = {HOTKEY_NEXT_ID: hotkey_next_var, HOTKEY_PREV_ID: hotkey_prev_var}
    hotkey_labels = {HOTKEY_NEXT_ID: "Next page", HOTKEY_PREV_ID: "Previous page"}

    def on_hotkey(hotkey_id: int) -> None:
        command = hotkey_commands.get(hotkey_id)
        if command is not None:
            on_ui(lambda: page_turn(command, from_hotkey=True))

    hotkeys = GlobalHotkeys(on_hotkey)

    def apply_hotkeys(quiet: bool = False) -> None:
        cfg["hotkeys_enabled"] = bool(hotkeys_on_var.get())
        if not hotkeys_on_var.get():
            hotkeys.stop()
            hotkey_status.set("Global hotkeys are off.")
            save_config(cfg)
            return
        if not GlobalHotkeys.supported():
            hotkey_status.set("Global hotkeys work on Windows only.")
            return
        parsed: dict[int, Hotkey] = {}
        for hotkey_id, var in hotkey_vars.items():
            try:
                parsed[hotkey_id] = parse_hotkey(var.get())
            except ValueError as e:
                hotkey_status.set(f"{hotkey_labels[hotkey_id]}: {e}")
                return
            var.set(parsed[hotkey_id].text)
        if parsed[HOTKEY_NEXT_ID].text == parsed[HOTKEY_PREV_ID].text:
            hotkey_status.set("Next page and Previous page need different shortcuts.")
            return
        cfg["hotkey_next"] = parsed[HOTKEY_NEXT_ID].text
        cfg["hotkey_prev"] = parsed[HOTKEY_PREV_ID].text
        save_config(cfg)

        def report(refused: list[int]) -> None:
            def apply():
                if refused:
                    names = ", ".join(f"{hotkey_labels[i]} ({parsed[i].text})" for i in refused)
                    msg = f"Windows refused {names}; another app may already use it. Pick another shortcut."
                else:
                    msg = (
                        f"Active: Next page {parsed[HOTKEY_NEXT_ID].text}, "
                        f"Previous page {parsed[HOTKEY_PREV_ID].text}."
                    )
                hotkey_status.set(msg)
                if refused or not quiet:
                    log(f"Hotkeys: {msg}")

            on_ui(apply)

        hotkeys.start(parsed, report)

    def record_hotkey(hotkey_id: int) -> None:
        dialog = tk.Toplevel(root)
        dialog.title("Record shortcut")
        dialog.transient(root)
        dialog.resizable(False, False)
        prompt = tk.StringVar(value="Press the shortcut, for example Ctrl+Alt+Right.\nEsc cancels.")
        ttk.Label(dialog, textvariable=prompt, padding=16, justify="center").pack()
        held: set[str] = set()
        # The app's own hotkeys would swallow the keys being recorded.
        hotkeys.stop()

        def finish(text: str | None) -> None:
            dialog.grab_release()
            dialog.destroy()
            if text:
                hotkey_vars[hotkey_id].set(text)
            apply_hotkeys(quiet=not hotkeys_on_var.get())

        def on_press(event):
            mod = MODIFIER_KEYSYMS.get(event.keysym)
            if mod:
                held.add(mod)
                prompt.set(format_hotkey(held, "...") + "\nEsc cancels.")
                return "break"
            if event.keysym == "Escape" and not held:
                finish(None)
                return "break"
            name = keysym_to_key_name(event.keysym)
            if name is None:
                prompt.set(f"{event.keysym} can't be used. Try another key.\nEsc cancels.")
                return "break"
            text = format_hotkey(held, name)
            try:
                parse_hotkey(text)
            except ValueError as e:
                prompt.set(f"{e}\nEsc cancels.")
                return "break"
            finish(text)
            return "break"

        def on_release(event):
            mod = MODIFIER_KEYSYMS.get(event.keysym)
            if mod:
                held.discard(mod)
            return "break"

        dialog.bind("<KeyPress>", on_press)
        dialog.bind("<KeyRelease>", on_release)
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        dialog.update_idletasks()
        dialog.grab_set()
        dialog.focus_force()

    for hotkey_id, btn in record_buttons.items():
        btn.configure(command=lambda i=hotkey_id: record_hotkey(i))
    apply_hotkeys_btn.configure(command=apply_hotkeys)
    hotkeys_on_var.trace_add("write", lambda *_: apply_hotkeys())

    # ---- tray icon ----
    tray: list = [None]
    last_notify = [0.0]

    def tray_notify(message: str) -> None:
        icon = tray[0]
        if icon is None or time.monotonic() - last_notify[0] < 10:
            return
        last_notify[0] = time.monotonic()
        try:
            icon.notify(message, APP_NAME)
        except Exception:  # noqa: BLE001 - notifications are best effort
            pass

    def show_window() -> None:
        root.deiconify()
        root.lift()
        root.focus_force()

    def start_tray() -> None:
        if sys.platform != "win32":
            return
        try:
            import pystray
        except Exception as e:  # noqa: BLE001 - the app still works without a tray
            log(f"Tray icon unavailable: {e}")
            return
        menu = pystray.Menu(
            pystray.MenuItem("Show", lambda icon, item: on_ui(show_window), default=True),
            pystray.MenuItem("Next page", lambda icon, item: on_ui(lambda: page_turn(REMOTE_NEXT_PAGE, True))),
            pystray.MenuItem("Previous page", lambda icon, item: on_ui(lambda: page_turn(REMOTE_PREV_PAGE, True))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda icon, item: on_ui(quit_app)),
        )
        icon = pystray.Icon("CrossDiTo Companion", make_tray_image(), APP_NAME, menu)
        try:
            icon.run_detached()
        except Exception as e:  # noqa: BLE001
            log(f"Tray icon unavailable: {e}")
            return
        tray[0] = icon

    tray_var.trace_add("write", lambda *_: (cfg.__setitem__("keep_in_tray", bool(tray_var.get())), save_config(cfg)))

    # ---- Weather tab ----
    weather = ttk.Frame(notebook, padding=10)
    notebook.add(weather, text="Weather")

    fetch_status = tk.StringVar(value="")
    fields: dict[str, tk.StringVar] = {}
    labels = [
        ("city", "City"),
        ("temp", "Temperature (°C)"),
        ("feels", "Feels like (°C)"),
        ("min", "Min (°C)"),
        ("max", "Max (°C)"),
        ("humidity", "Humidity (%)"),
        ("wind", "Wind (km/h)"),
    ]
    fetch_btn = ttk.Button(weather, text="Fetch weather (Open-Meteo)")
    fetch_btn.grid(row=0, column=0, columnspan=2, sticky="we")
    ttk.Label(weather, textvariable=fetch_status, foreground="#555").grid(row=1, column=0, columnspan=2, sticky="w")
    for i, (key, text) in enumerate(labels, start=2):
        ttk.Label(weather, text=text).grid(row=i, column=0, sticky="w", pady=3)
        var = tk.StringVar(value=cfg.get("city", "Hanoi") if key == "city" else "")
        fields[key] = var
        ttk.Entry(weather, textvariable=var, width=30).grid(row=i, column=1, sticky="we", pady=3)
    cond_var = tk.StringVar(value=WeatherCondition.CLOUDY.name)
    row = len(labels) + 2
    ttk.Label(weather, text="Condition").grid(row=row, column=0, sticky="w", pady=3)
    ttk.Combobox(
        weather, textvariable=cond_var, values=[c.name for c in WeatherCondition], state="readonly"
    ).grid(row=row, column=1, sticky="we", pady=3)
    send_btn = ttk.Button(weather, text="Send to X4")
    send_btn.grid(row=row + 1, column=0, columnspan=2, sticky="we", pady=(10, 0))
    weather.columnconfigure(1, weight=1)

    def fill_fields(w: WeatherData) -> None:
        fields["city"].set(w.location)
        fields["temp"].set(f"{w.temperature_deci_c / 10:g}")
        fields["feels"].set(f"{w.feels_like_deci_c / 10:g}")
        fields["min"].set(f"{w.temp_min_deci_c / 10:g}")
        fields["max"].set(f"{w.temp_max_deci_c / 10:g}")
        fields["humidity"].set(str(w.humidity))
        fields["wind"].set(str(w.wind_kph))
        cond_var.set(w.condition.name)

    def read_fields() -> WeatherData:
        def deci(key: str) -> int:
            return round(parse_number(fields[key].get()) * 10)

        wind_text = fields["wind"].get().strip()
        return WeatherData(
            location=fields["city"].get().strip(),
            temperature_deci_c=deci("temp"),
            feels_like_deci_c=deci("feels"),
            temp_min_deci_c=deci("min"),
            temp_max_deci_c=deci("max"),
            humidity=int(parse_number(fields["humidity"].get())),
            wind_kph=round(parse_number(wind_text)) if wind_text else 0,
            condition=WeatherCondition[cond_var.get()],
        )

    def run_bg(work: Callable[[], object], done: Callable[[bool, object], None]) -> None:
        def target():
            try:
                result = work()
                on_ui(lambda: done(True, result))
            except Exception as exc:
                on_ui(lambda exc=exc: done(False, str(exc) or exc.__class__.__name__))

        threading.Thread(target=target, daemon=True).start()

    def on_fetch() -> None:
        city = fields["city"].get().strip()
        cfg["city"] = city
        save_config(cfg)
        fetch_status.set("Fetching...")

        def done(ok: bool, result) -> None:
            if ok:
                fill_fields(result)
                fetch_status.set("Fetched, check values, then press Send")
            else:
                fetch_status.set(f"Fetch failed: {result}")

        run_bg(lambda: fetch_weather(city), done)

    def send(w: WeatherData) -> None:
        def done(ok: bool, msg: str) -> None:
            on_ui(lambda: log(f"Weather {w.location}: {msg}" if ok else f"Send failed: {msg}"))

        ble.send_weather(w, done)

    def on_send() -> None:
        try:
            w = read_fields()
            encode_weather_payload(w)  # validate before sending
        except (ValueError, KeyError) as exc:
            messagebox.showerror(APP_NAME, f"Check the weather values: {exc}")
            return
        if not ble.connected:
            messagebox.showinfo(APP_NAME, "Connect to the reader on the Reader tab first.")
            return
        send(w)

    fetch_btn.configure(command=on_fetch)
    send_btn.configure(command=on_send)

    # Auto-send loop
    next_auto = [0.0]

    def auto_tick() -> None:
        cfg["auto_send"] = auto_var.get()
        try:
            minutes = max(1, int(interval_var.get()))
        except ValueError:
            minutes = 1
        cfg["auto_minutes"] = minutes
        if auto_var.get() and ble.connected and time.monotonic() >= next_auto[0]:
            next_auto[0] = time.monotonic() + minutes * 60
            city = fields["city"].get().strip()

            def done(ok: bool, result) -> None:
                if ok:
                    fill_fields(result)
                    send(result)
                else:
                    log(f"Auto-send fetch failed: {result}")

            run_bg(lambda: fetch_weather(city), done)
        root.after(5000, auto_tick)

    # ---- USB tab ----
    usb = ttk.Frame(notebook, padding=10)
    notebook.add(usb, text="USB")
    usb_link: list[UsbLink | None] = [None]
    port_var = tk.StringVar()
    usb_status = tk.StringVar(value="Plug in the reader with a USB data cable and stay on its Home screen.")
    cwd_var = tk.StringVar(value="/")
    port_map: dict[str, str] = {}

    top = ttk.Frame(usb)
    top.pack(fill="x")
    port_box = ttk.Combobox(top, textvariable=port_var, width=40, state="readonly")
    port_box.pack(side="left")
    ttk.Button(top, text="Refresh", command=lambda: refresh_ports()).pack(side="left", padx=4)
    usb_btn = ttk.Button(top, text="Open")
    usb_btn.pack(side="left")
    ttk.Label(usb, textvariable=usb_status, wraplength=660).pack(anchor="w", pady=6)

    nav = ttk.Frame(usb)
    nav.pack(fill="x")
    ttk.Button(nav, text="Up", command=lambda: go_up()).pack(side="left")
    ttk.Entry(nav, textvariable=cwd_var).pack(side="left", fill="x", expand=True, padx=4)
    ttk.Button(nav, text="List", command=lambda: refresh_dir()).pack(side="left")

    tree_items: dict[str, RemoteEntry] = {}
    tree = ttk.Treeview(usb, columns=("size",), height=12)
    tree.heading("#0", text="Name")
    tree.heading("size", text="Size")
    tree.column("size", width=110, anchor="e")
    tree.pack(fill="both", expand=True, pady=6)

    actions = ttk.Frame(usb)
    actions.pack(fill="x")
    progress = ttk.Progressbar(usb, mode="determinate")
    progress.pack(fill="x", pady=(6, 0))

    def refresh_ports() -> None:
        try:
            ports = UsbLink.list_ports()
        except Exception as exc:
            usb_status.set(f"Cannot list COM ports: {exc}")
            return
        port_map.clear()
        port_map.update({label: dev for dev, label in ports})
        port_box.configure(values=list(port_map))
        if ports and not port_var.get():
            port_var.set(ports[0][1])

    def need_link() -> UsbLink | None:
        if usb_link[0] is None:
            messagebox.showinfo(APP_NAME, "Open the reader's COM port first.")
        return usb_link[0]

    def usb_job(work: Callable[[UsbLink], object], done: Callable[[object], None], busy: str) -> None:
        link = need_link()
        if link is None:
            return
        usb_status.set(busy)

        def finish(ok: bool, result) -> None:
            progress.configure(value=0)
            if ok:
                done(result)
            else:
                hint = " (go to the Home screen on the reader)" if "not_on_home" in str(result) else ""
                usb_status.set(f"Error: {result}{hint}")

        run_bg(lambda: work(link), finish)

    def set_progress(cur: int, total: int) -> None:
        on_ui(lambda: progress.configure(maximum=max(total, 1), value=cur))

    def on_usb_open() -> None:
        if usb_link[0] is not None:
            usb_link[0].close()
            usb_link[0] = None
            usb_btn.configure(text="Open")
            usb_status.set("Port closed")
            return
        device = port_map.get(port_var.get())
        if not device:
            usb_status.set("Pick the reader's COM port first")
            return
        try:
            usb_link[0] = UsbLink.open(device)
        except Exception as exc:
            usb_status.set(f"Cannot open {device}: {exc}")
            return
        usb_btn.configure(text="Close")
        cfg["usb_port"] = device
        save_config(cfg)

        def done(info) -> None:
            usb_status.set(
                f"Connected: device {info.get('device', '?')}, firmware {info.get('firmware', '?')}, "
                f"free heap {info.get('free', '?')} bytes"
            )
            refresh_dir()

        usb_job(lambda link: link.status(), done, "Reading device status...")

    usb_btn.configure(command=on_usb_open)

    def refresh_dir() -> None:
        path = cwd_var.get().strip() or "/"

        def done(entries) -> None:
            tree.delete(*tree.get_children())
            tree_items.clear()
            for e in entries:
                iid = tree.insert("", "end", text=("[dir] " if e.is_dir else "") + e.name,
                                  values=("" if e.is_dir else f"{e.size:,}",))
                tree_items[iid] = e
            usb_status.set(f"{path}: {len(entries)} items")

        usb_job(lambda link: link.list_dir(path), done, f"Listing {path}...")

    def selected() -> tuple[str, bool] | None:
        sel = tree.selection()
        entry = tree_items.get(sel[0]) if sel else None
        return (entry.name, entry.is_dir) if entry else None

    def go_up() -> None:
        path = cwd_var.get().rstrip("/")
        cwd_var.set(path.rsplit("/", 1)[0] or "/")
        refresh_dir()

    def on_open_item(_event=None) -> None:
        item = selected()
        if item and item[1]:
            cwd_var.set(remote_join(cwd_var.get(), item[0]))
            refresh_dir()

    tree.bind("<Double-1>", on_open_item)

    def on_upload() -> None:
        files = filedialog.askopenfilenames(title="Send files to the reader")
        if not files:
            return
        folder = cwd_var.get().strip() or "/"

        def work(link: UsbLink):
            for f in files:
                data = Path(f).read_bytes()
                link.upload(data, remote_join(folder, Path(f).name), set_progress)
            return len(files)

        usb_job(work, lambda n: (usb_status.set(f"Uploaded {n} file(s)"), refresh_dir()), "Uploading...")

    def on_download() -> None:
        item = selected()
        if not item or item[1]:
            messagebox.showinfo(APP_NAME, "Select a file first.")
            return
        target = filedialog.asksaveasfilename(initialfile=item[0])
        if not target:
            return
        remote = remote_join(cwd_var.get(), item[0])

        def work(link: UsbLink):
            Path(target).write_bytes(link.download(remote, set_progress))
            return target

        usb_job(work, lambda t: usb_status.set(f"Saved {t}"), f"Downloading {item[0]}...")

    def on_delete() -> None:
        item = selected()
        if not item:
            return
        kind = "folder and everything in it" if item[1] else "file"
        if not messagebox.askyesno(APP_NAME, f"Delete the {kind} '{item[0]}' from the reader?"):
            return
        remote = remote_join(cwd_var.get(), item[0])
        usb_job(lambda link: link.remove(remote), lambda _: refresh_dir(), f"Deleting {item[0]}...")

    def on_mkdir() -> None:
        from tkinter import simpledialog

        name = simpledialog.askstring(APP_NAME, "New folder name:")
        if not name:
            return
        remote = remote_join(cwd_var.get(), name.strip("/"))
        usb_job(lambda link: link.mkdir(remote), lambda _: refresh_dir(), "Creating folder...")

    shot_ref: list[object] = [None]

    def on_screenshot() -> None:
        def done(raw) -> None:
            try:
                img = screenshot_to_image(raw)
            except ValueError as exc:
                usb_status.set(str(exc))
                return
            target = filedialog.asksaveasfilename(
                defaultextension=".png", initialfile=time.strftime("x4-%Y%m%d-%H%M%S.png")
            )
            if target:
                img.save(target)
            from PIL import ImageTk

            win = tk.Toplevel(root)
            win.title("Reader screen")
            preview = img.convert("L").resize((240, 400))
            shot_ref[0] = ImageTk.PhotoImage(preview)
            ttk.Label(win, image=shot_ref[0]).pack(padx=8, pady=8)
            usb_status.set(f"Screenshot saved to {target}" if target else "Screenshot taken")

        usb_job(lambda link: link.screenshot(), done, "Taking screenshot...")

    for text, cmd in (
        ("Upload...", on_upload),
        ("Download...", on_download),
        ("New folder", on_mkdir),
        ("Delete", on_delete),
        ("Screenshot", on_screenshot),
    ):
        ttk.Button(actions, text=text, command=cmd).pack(side="left", padx=(0, 4))

    # ---- main loop plumbing ----
    def pump() -> None:
        while True:
            try:
                fn = ui_queue.get_nowait()
            except queue.Empty:
                break
            fn()
        root.after(50, pump)

    hidden_notice = [False]

    def quit_app() -> None:
        save_config(cfg)
        hotkeys.stop()
        if tray[0] is not None:
            try:
                tray[0].stop()
            except Exception:  # noqa: BLE001
                pass
            tray[0] = None
        if usb_link[0] is not None:
            usb_link[0].close()
        root.destroy()

    def on_close() -> None:
        if tray[0] is not None and tray_var.get():
            root.withdraw()
            if not hidden_notice[0]:
                hidden_notice[0] = True
                tray_notify("Still running in the tray. Right-click the icon to quit.")
            return
        quit_app()

    root.protocol("WM_DELETE_WINDOW", on_close)
    if sys.platform != "win32":
        tray_check.configure(state="disabled")
    start_tray()
    if hotkeys_on_var.get():
        apply_hotkeys(quiet=True)
    refresh_ports()
    pump()
    auto_tick()
    root.mainloop()


def self_check(out_path: str) -> int:
    """Used by CI on the packaged exe: import every runtime dependency."""
    import bleak  # noqa: F401
    import serial.tools.list_ports  # noqa: F401

    if sys.platform == "win32":
        # bleak picks its backend lazily; import it so a frozen build fails here.
        from bleak.backends.winrt.client import BleakClientWinRT  # noqa: F401
        from bleak.backends.winrt.scanner import BleakScannerWinRT  # noqa: F401
    from PIL import Image  # noqa: F401

    if sys.platform == "win32":
        import pystray  # noqa: F401
        import pystray._win32  # noqa: F401

        make_tray_image()
        parse_hotkey(DEFAULT_HOTKEY_NEXT)

    frame = encode_weather_frame(
        WeatherData("Hanoi", 270, 290, 240, 300, 76, WeatherCondition.CLOUDY, 12, 1789986000)
    )
    Path(out_path).write_text(f"ok {APP_VERSION} {frame.hex()}\n", "utf-8")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--self-check":
        sys.exit(self_check(sys.argv[2]))
    run_gui()
