"""Tests for the protocol encoders and the USB serial client.

Run: uv run --with pytest --with pillow pytest windows-companion/tests
"""

import importlib.util
import struct
import sys
import time
import zlib
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "x4_companion", Path(__file__).resolve().parents[1] / "x4_companion.py"
)
x4 = importlib.util.module_from_spec(_SPEC)
sys.modules["x4_companion"] = x4
_SPEC.loader.exec_module(x4)


# --- BLE companion protocol -------------------------------------------------


def test_weather_frame_matches_protocol_doc_vector():
    # Vector from docs/companion-protocol.md ("Example").
    data = x4.WeatherData(
        location="Hanoi",
        temperature_deci_c=270,
        feels_like_deci_c=290,
        temp_min_deci_c=240,
        temp_max_deci_c=300,
        humidity=76,
        condition=x4.WeatherCondition.CLOUDY,
        wind_kph=12,
        timestamp=1789986000,
    )
    expected = bytes.fromhex(
        "01 01 00 19 02 01 0E 01 22 00 F0 01 2C 4C"
        " 00 00 00 00 6A B1 04 D0 05 48 61 6E 6F 69 0C"
    )
    assert x4.encode_weather_frame(data) == expected


def test_negative_temperature_is_twos_complement():
    data = x4.WeatherData("X", -50, 0, 0, 0, 10)
    payload = x4.encode_weather_payload(data)
    assert struct.unpack(">h", payload[1:3])[0] == -50


def test_location_truncation_keeps_utf8_boundary():
    raw = x4.truncate_utf8("Hà Nội — 河内 河内 河内 河内", 31)
    assert len(raw) <= 31
    raw.decode("utf-8")  # must not raise


def test_location_payload_lengths():
    data = x4.WeatherData("Hà Nội — 河内", 0, 0, 0, 0, 0)
    payload = x4.encode_weather_payload(data)
    loc_len = payload[18]
    assert len(payload) == 20 + loc_len
    assert payload[19 : 19 + loc_len].decode("utf-8") == "Hà Nội — 河内"


def test_humidity_out_of_range_rejected():
    with pytest.raises(ValueError):
        x4.encode_weather_payload(x4.WeatherData("X", 0, 0, 0, 0, 101))


def test_chunking_round_trip():
    frame = bytes(range(60))
    parts = x4.chunk(frame, 20)
    assert [len(p) for p in parts] == [20, 20, 20]
    assert b"".join(parts) == frame


def test_decode_status():
    assert x4.decode_status(bytes([1, 1, 5])) == (1, True, 5)


def test_wmo_mapping():
    assert x4.wmo_to_condition(0) is x4.WeatherCondition.CLEAR
    assert x4.wmo_to_condition(61) is x4.WeatherCondition.RAIN
    assert x4.wmo_to_condition(1234) is x4.WeatherCondition.UNKNOWN


def test_fetch_weather_parses_open_meteo():
    responses = {
        "geocoding": {"results": [{"name": "Hanoi", "latitude": 21.0, "longitude": 105.8}]},
        "forecast": {
            "current": {
                "temperature_2m": 16.2,
                "apparent_temperature": 15.4,
                "relative_humidity_2m": 85,
                "wind_speed_10m": 7.6,
                "weather_code": 61,
            },
            "daily": {"temperature_2m_max": [17.0], "temperature_2m_min": [14.3]},
        },
    }

    def fake_get(url: str) -> dict:
        return responses["geocoding" if "geocoding" in url else "forecast"]

    w = x4.fetch_weather("Hanoi", fake_get)
    assert (w.temperature_deci_c, w.feels_like_deci_c, w.temp_min_deci_c, w.temp_max_deci_c) == (162, 154, 143, 170)
    assert w.humidity == 85 and w.wind_kph == 8 and w.condition is x4.WeatherCondition.RAIN


def test_parse_number_accepts_decimal_comma():
    assert x4.parse_number("16,2") == pytest.approx(16.2)


# --- USB serial client against a fake reader ---------------------------------


class FakeReader:
    """Minimal device side of src/network/UsbSerialFileTransfer.cpp."""

    def __init__(self):
        self.out = bytearray()  # device -> host
        self.files: dict[str, bytes] = {"/Books/a.epub": b"hello epub"}
        self.inbuf = bytearray()
        self.upload = None  # (path, size, received bytearray, crc_pending)
        self.in_waiting = 0

    # pyserial-like API used by UsbLink
    def write(self, data: bytes) -> int:
        self.inbuf += data
        self._process()
        return len(data)

    def read(self, n: int) -> bytes:
        if not self.out:
            time.sleep(0.001)
            return b""
        data = bytes(self.out[:n])
        del self.out[:n]
        return data

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.out.clear()

    def close(self):
        pass

    def _emit(self, text: str):
        # Interleave a log line to prove the client filters it.
        self.out += b"[123] [INF] noise from logger\n" + text.encode()

    def _take_path(self):
        if len(self.inbuf) < 2:
            return None
        n = self.inbuf[0] | (self.inbuf[1] << 8)
        if len(self.inbuf) < 2 + n:
            return None
        path = bytes(self.inbuf[2 : 2 + n]).decode()
        del self.inbuf[: 2 + n]
        return path

    def _process(self):
        if self.upload is not None:
            path, size, got = self.upload
            if len(got) < size:
                take = min(size - len(got), len(self.inbuf))
                before = len(got)
                got += self.inbuf[:take]
                del self.inbuf[:take]
                # ACK after every completed 256-byte chunk and after the final flush.
                for boundary in range(before // 256 + 1, len(got) // 256 + 1):
                    if boundary * 256 <= len(got):
                        self.out.append(0x06)
                if len(got) == size and size % 256:
                    self.out.append(0x06)
            if len(got) == size and len(self.inbuf) >= 4:
                (crc,) = struct.unpack("<I", self.inbuf[:4])
                del self.inbuf[:4]
                self.upload = None
                if crc == zlib.crc32(got) & 0xFFFFFFFF:
                    self.files[path] = bytes(got)
                    self._emit("OK\n")
                else:
                    self._emit("ERR:crc\n")
            return

        if self.inbuf.startswith(b"CMD:SCREENSHOT\n"):
            del self.inbuf[:15]
            frame = bytes([0xFF]) * 48000
            self.out += b"SCREENSHOT_START:48000\n" + frame + b"SCREENSHOT_END\n"
            return
        if not self.inbuf.startswith(b"CMND") or len(self.inbuf) < 5:
            return
        sub = chr(self.inbuf[4])
        rest = self.inbuf[5:]
        self.inbuf = bytearray(rest)
        if sub == "S":
            self._emit("STATUS:protocol=1,device=x4pro,firmware=1.5.2,free=100,largest=50\n")
        elif sub == "A":
            path = self._take_path()
            self._emit(f"DIR:{path}\nd|Notes\nf|a.epub|10|0\nEND\n")
        elif sub == "W":
            path = self._take_path()
            (size,) = struct.unpack("<I", self.inbuf[:4])
            del self.inbuf[:4]
            self.upload = (path, size, bytearray())
            self._emit("READY\n")
            self._process()
        elif sub == "T":
            path = self._take_path()
            data = self.files.get(path)
            if data is None:
                self._emit("ERR:fopen\n")
                return
            self._emit("READY\n")
            self.out += struct.pack("<I", len(data)) + data + struct.pack("<I", zlib.crc32(data))
        elif sub == "R":
            path = self._take_path()
            self._emit("OK\n" if self.files.pop(path, None) is not None else "ERR:not_found\n")
        elif sub == "K":
            self._take_path()
            self._emit("OK\n")


@pytest.fixture
def link():
    return x4.UsbLink(FakeReader())


def test_usb_status(link):
    info = link.status()
    assert info["device"] == "x4pro" and info["firmware"] == "1.5.2"


def test_usb_list(link):
    entries = link.list_dir("/Books")
    assert [(e.name, e.is_dir, e.size) for e in entries] == [("Notes", True, 0), ("a.epub", False, 10)]


@pytest.mark.parametrize("size", [0, 1, 255, 256, 257, 1000, 4096])
def test_usb_upload_sizes(link, size):
    data = bytes((i * 7) & 0xFF for i in range(size))
    link.upload(data, "/Books/new.bin")
    assert link.port.files["/Books/new.bin"] == data


def test_usb_download(link):
    assert link.download("/Books/a.epub") == b"hello epub"


def test_usb_errors_surface(link):
    with pytest.raises(x4.UsbError, match="not_found"):
        link.remove("/missing")
    with pytest.raises(x4.UsbError, match="fopen"):
        link.download("/missing")


def test_usb_screenshot(link):
    raw = link.screenshot()
    img = x4.screenshot_to_image(raw)
    assert img.size == (480, 800)


def test_remote_join():
    assert x4.remote_join("/", "a") == "/a"
    assert x4.remote_join("/Books/", "a") == "/Books/a"


def test_esp_rom_crc_matches_zlib_for_check_vector():
    # esp_rom_crc32_le(0, "123456789", 9) is the standard CRC-32 check value.
    assert zlib.crc32(b"123456789") == 0xCBF43926


def test_remote_frames_match_firmware_vector():
    assert x4.encode_remote_frame(x4.REMOTE_NEXT_PAGE) == bytes.fromhex("0106000101")
    assert x4.encode_remote_frame(x4.REMOTE_PREV_PAGE) == bytes.fromhex("0106000102")


def test_remote_frame_rejects_unknown_command():
    with pytest.raises(ValueError):
        x4.encode_remote_frame(3)


def test_normalize_ble_address_accepts_common_forms():
    assert x4.normalize_ble_address("aa:bb:cc:dd:ee:ff") == "AA:BB:CC:DD:EE:FF"
    assert x4.normalize_ble_address("AA-BB-CC-DD-EE-FF") == "AA:BB:CC:DD:EE:FF"
    assert x4.normalize_ble_address(" aabbccddeeff ") == "AA:BB:CC:DD:EE:FF"
    assert x4.normalize_ble_address("AA BB CC DD EE FF") == "AA:BB:CC:DD:EE:FF"


def test_normalize_ble_address_rejects_bad_input():
    assert x4.normalize_ble_address("") is None
    assert x4.normalize_ble_address(None) is None
    assert x4.normalize_ble_address("AA:BB:CC:DD:EE") is None
    assert x4.normalize_ble_address("GG:BB:CC:DD:EE:FF") is None


def test_describe_seen_devices_orders_by_signal():
    text = x4.describe_seen_devices([("11:11:11:11:11:11", None, -90), ("22:22:22:22:22:22", "Phone", -40)])
    lines = text.splitlines()
    assert "none named" in lines[0]
    assert lines[1].strip().startswith("22:22:22:22:22:22")
    assert "(no name)" in lines[2]
    assert "no Bluetooth LE devices" in x4.describe_seen_devices([])


class _FakeDevice:
    def __init__(self, address, name):
        self.address = address
        self.name = name


class _FakeAdv:
    def __init__(self, name):
        self.local_name = name
        self.rssi = -50
        self.service_uuids = []


def _install_fake_bleak(monkeypatch, clients):
    import types

    class Scanner:
        @staticmethod
        async def discover(timeout, return_adv):
            dev = _FakeDevice("AA:BB:CC:DD:EE:FF", x4.DEVICE_NAME)
            return {dev.address: (dev, _FakeAdv(x4.DEVICE_NAME))}

    class Client:
        def __init__(self, target, disconnected_callback=None):
            self.target = target
            self.on_drop = disconnected_callback
            self.is_connected = False
            clients.append(self)

        async def connect(self, timeout):
            self.is_connected = True

        async def disconnect(self):
            self.is_connected = False

        async def start_notify(self, uuid, cb):
            pass

        async def read_gatt_char(self, uuid):
            return bytes([x4.PROTOCOL_VERSION, 1, 0])

    fake = types.ModuleType("bleak")
    fake.BleakScanner = Scanner
    fake.BleakClient = Client
    monkeypatch.setitem(sys.modules, "bleak", fake)


def _wait(predicate, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_dropped_link_reconnects(monkeypatch):
    clients = []
    _install_fake_bleak(monkeypatch, clients)
    monkeypatch.setattr(x4, "RECONNECT_DELAY_S", 0.01)
    states = []
    link = x4.BleLink(lambda st, msg: states.append(st))
    results = []
    link.connect(None, lambda ok, msg: results.append((ok, msg)))
    assert _wait(lambda: results) and results[0][0]
    # The reader restarts Bluetooth when a book opens.
    clients[-1].is_connected = False
    link._loop.call_soon_threadsafe(clients[-1].on_drop, clients[-1])
    assert _wait(lambda: len(clients) == 2 and link.connected)
    assert "connecting" in states


def test_user_disconnect_does_not_reconnect(monkeypatch):
    clients = []
    _install_fake_bleak(monkeypatch, clients)
    monkeypatch.setattr(x4, "RECONNECT_DELAY_S", 0.01)
    link = x4.BleLink(lambda st, msg: None)
    results = []
    link.connect(None, lambda ok, msg: results.append(ok))
    assert _wait(lambda: results)
    done = []
    link.disconnect(lambda ok, msg: done.append(ok))
    assert _wait(lambda: done)
    link._loop.call_soon_threadsafe(clients[-1].on_drop, clients[-1])
    time.sleep(0.2)
    assert len(clients) == 1 and not link.connected


# --- Global hotkeys ---------------------------------------------------------


def test_parse_hotkey_default_shortcuts():
    nxt = x4.parse_hotkey(x4.DEFAULT_HOTKEY_NEXT)
    assert nxt.modifiers == x4.MOD_CONTROL | x4.MOD_ALT
    assert nxt.vk == 0x27  # VK_RIGHT
    assert nxt.text == "Ctrl+Alt+Right"
    prev = x4.parse_hotkey(x4.DEFAULT_HOTKEY_PREV)
    assert prev.vk == 0x25  # VK_LEFT


def test_parse_hotkey_is_case_and_space_insensitive_and_canonical():
    hotkey = x4.parse_hotkey(" shift + control + pagedown ")
    assert hotkey.modifiers == x4.MOD_CONTROL | x4.MOD_SHIFT
    assert hotkey.vk == 0x22
    assert hotkey.text == "Ctrl+Shift+PageDown"
    assert x4.parse_hotkey("win+n").text == "Win+N"
    assert x4.parse_hotkey("Alt+F5").vk == 0x74


def test_parse_hotkey_allows_bare_function_and_media_keys():
    assert x4.parse_hotkey("F9").modifiers == 0
    assert x4.parse_hotkey("MediaNext").vk == 0xB0
    assert x4.parse_hotkey("VolumeUp").vk == 0xAF


@pytest.mark.parametrize(
    "text",
    ["", "Ctrl+Alt", "Ctrl+Alt+Right+Left", "Ctrl+Bogus", "Right", "A", "Ctrl++Right"],
)
def test_parse_hotkey_rejects_unusable_text(text):
    with pytest.raises(ValueError):
        x4.parse_hotkey(text)


def test_keysym_to_key_name_maps_tk_keysyms():
    assert x4.keysym_to_key_name("Right") == "Right"
    assert x4.keysym_to_key_name("Prior") == "PageUp"
    assert x4.keysym_to_key_name("Next") == "PageDown"
    assert x4.keysym_to_key_name("space") == "Space"
    assert x4.keysym_to_key_name("a") == "A"
    assert x4.keysym_to_key_name("7") == "7"
    assert x4.keysym_to_key_name("F12") == "F12"
    assert x4.keysym_to_key_name("KP_4") == "Numpad4"
    assert x4.keysym_to_key_name("XF86AudioNext") == "MediaNext"
    assert x4.keysym_to_key_name("Caps_Lock") is None


def test_recorded_shortcut_round_trips_through_parser():
    text = x4.format_hotkey({"Alt", "Ctrl"}, x4.keysym_to_key_name("Next"))
    assert text == "Ctrl+Alt+PageDown"
    assert x4.parse_hotkey(text).text == text


def test_global_hotkeys_is_a_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(x4.sys, "platform", "linux")
    reports = []
    hk = x4.GlobalHotkeys(lambda _id: None)
    hk.start({x4.HOTKEY_NEXT_ID: x4.parse_hotkey("Ctrl+Alt+Right")}, reports.append)
    hk.stop()
    assert reports == [[]]


def test_tray_image_renders():
    img = x4.make_tray_image()
    assert img.size == (64, 64)
