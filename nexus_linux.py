#!/usr/bin/env python3
"""Native Linux control primitives for the HYTE THICC Q60.

This module intentionally uses the public Q60 firmware protocol published by
HYTE's Nexus Playground.  It does not depend on the Windows-only Nexus
application: the cooler controller is a CDC serial device and its display is
an Android device exposed over ADB.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import select
import shutil
import subprocess
import tempfile
import termios
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
MEDIA_DIR = DATA_DIR / "media"
DISPLAY_CONFIG_PATH = DATA_DIR / "display.json"
BUNDLED_ADB = ROOT / "tools" / "platform-tools" / "adb"
Q60_VENDOR_ID = "3402"
Q60_PRODUCT_ID = "0400"
Q60_DISPLAY_VENDOR_ID = "0e8d"
Q60_DISPLAY_PRODUCT_ID = "2048"
Q60_DISPLAY_SIZE = (720, 1280)


class NexusLinuxError(RuntimeError):
    """Base error emitted by the Linux Nexus implementation."""


class Q60PermissionError(NexusLinuxError):
    """The current user cannot open the Q60 CDC serial device."""


class Q60ProtocolError(NexusLinuxError):
    """The Q60 returned an incomplete or invalid firmware response."""


class ADBError(NexusLinuxError):
    """The Q60 display is unavailable through Android Debug Bridge."""


DEVICE_TYPES = {
    0x01: "LS10",
    0x02: "LS30",
    0x03: "FP12",
    0x04: "FP12 Duo",
    0x05: "FP12 Trio",
    0x06: "LN4060",
    0x07: "LN70",
}
COOLING_MODES = {1: "software", 2: "motherboard", 3: "temperatura"}
DEFAULT_COOLING_MODES = {1: "motherboard", 2: "temperatura"}
FAN_ORIENTATIONS = {0: "trás", 1: "baixo", 2: "cima", 3: "frente"}
FAN_DIRECTIONS = {1: "entrada", 2: "exaustão", 3: "sem fans"}
WARNINGS = {
    0: "nenhum",
    1: "mais de 18 dispositivos em um canal",
    2: "mais de 34 dispositivos conectados",
    3: "mais de 249 LEDs em um canal",
    4: "sobrecarga de corrente no canal Type-C",
    5: "sobrecarga de corrente no canal Type-M",
}

# Official Q60 pump thermistor lookup table (temperature Celsius -> voltage).
THERMISTOR_VOLTAGES = {
    1: 3.033, 2: 3.025, 3: 3.012, 4: 3.009, 5: 3.000, 6: 2.995,
    7: 2.987, 8: 2.980, 9: 2.976, 10: 2.968, 11: 2.954, 12: 2.949,
    13: 2.943, 14: 2.932, 15: 2.918, 16: 2.890, 17: 2.882, 18: 2.874,
    19: 2.866, 20: 2.840, 21: 2.832, 22: 2.826, 23: 2.789, 24: 2.773,
    25: 2.755, 26: 2.740, 27: 2.715, 28: 2.694, 29: 2.682, 30: 2.669,
    31: 2.644, 32: 2.631, 33: 2.611, 34: 2.591, 35: 2.570, 36: 2.555,
    37: 2.530, 38: 2.515, 39: 2.496, 40: 2.469, 41: 2.452, 42: 2.433,
    43: 2.408, 44: 2.387, 45: 2.361, 46: 2.346, 47: 2.318, 48: 2.299,
    49: 2.277, 50: 2.261, 51: 2.233, 52: 2.207, 53: 2.180, 54: 2.155,
    55: 2.133, 56: 2.103, 57: 2.084, 58: 2.058, 59: 2.034, 60: 2.011,
    61: 1.988, 62: 1.964, 63: 1.930, 64: 1.911, 65: 1.884, 66: 1.858,
    67: 1.836, 68: 1.807, 69: 1.781, 70: 1.761, 71: 1.734, 72: 1.704,
    73: 1.681, 74: 1.654, 75: 1.643,
}


def _run(command: Sequence[str], *, timeout: float = 15, binary: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(command),
        capture_output=True,
        text=not binary,
        check=False,
        timeout=timeout,
    )


def _error_from_result(result: subprocess.CompletedProcess, fallback: str) -> str:
    output = result.stderr if result.stderr else result.stdout
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    return (output or fallback).strip()


def safe_filename(name: str) -> str:
    result = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(name).name).strip(".-")
    return result or "media"


def validate_color(value: str) -> str:
    color = value.strip().lstrip("#")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
        raise ValueError("A cor deve ter seis dígitos hexadecimais, por exemplo 00AAFF.")
    return color.upper()


def color_to_rgb(value: str) -> tuple[int, int, int]:
    color = validate_color(value)
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def find_adb() -> Optional[str]:
    configured = os.environ.get("HYTE_CONTROL_ADB")
    candidates = [configured, str(BUNDLED_ADB), shutil.which("adb")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def list_adb_devices() -> List[Dict[str, str]]:
    adb = find_adb()
    if not adb:
        return []
    result = _run([adb, "devices", "-l"])
    if result.returncode != 0:
        return []
    devices: List[Dict[str, str]] = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) < 2:
            continue
        metadata: Dict[str, str] = {"serial": fields[0], "state": fields[1]}
        for field in fields[2:]:
            if ":" in field:
                key, value = field.split(":", 1)
                metadata[key] = value
        devices.append(metadata)
    return devices


def find_q60_display() -> Optional[Dict[str, str]]:
    for device in list_adb_devices():
        haystack = " ".join(device.values()).lower()
        if "hyte_q60" in haystack or "tb8167p3_bsp" in haystack or "q60" in haystack:
            return device
    return None


def require_q60_display(serial: Optional[str] = None) -> str:
    if serial:
        return serial
    device = find_q60_display()
    if not device:
        raise ADBError(
            "A tela HYTE Q60 não apareceu no ADB. Conecte o USB interno e verifique "
            "com `tools/platform-tools/adb devices -l`."
        )
    if device.get("state") != "device":
        raise ADBError(f"A tela Q60 está em estado '{device.get('state')}', não pronta para uso.")
    return device["serial"]


def run_adb(args: Sequence[str], *, serial: Optional[str] = None, timeout: float = 20,
            binary: bool = False) -> subprocess.CompletedProcess:
    adb = find_adb()
    if not adb:
        raise ADBError("ADB não está disponível. Execute a instalação de dependências do projeto.")
    command = [adb]
    if serial:
        command += ["-s", serial]
    command += list(args)
    try:
        result = _run(command, timeout=timeout, binary=binary)
    except subprocess.TimeoutExpired as exc:
        raise ADBError(f"ADB excedeu o tempo limite ao executar {' '.join(args)}.") from exc
    if result.returncode != 0:
        raise ADBError(_error_from_result(result, "Comando ADB falhou."))
    return result


def q60_screenshot(destination: Path, serial: Optional[str] = None) -> Path:
    serial = require_q60_display(serial)
    result = run_adb(["exec-out", "screencap", "-p"], serial=serial, binary=True)
    if not result.stdout.startswith(b"\x89PNG"):
        raise ADBError("A tela Q60 não retornou uma captura PNG válida.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(result.stdout)
    return destination


def launch_q60_dashboard(port: int, serial: Optional[str] = None, immersive: bool = True) -> str:
    """Expose localhost to Q60 through ADB and open the local display dashboard."""
    serial = require_q60_display(serial)
    run_adb(["reverse", f"tcp:{port}", f"tcp:{port}"], serial=serial)
    if immersive:
        # This hides Android system bars where the firmware allows it. Chromium's
        # own URL bar is controlled by the Android browser and remains harmless.
        run_adb(["shell", "settings", "put", "global", "policy_control", "immersive.full=org.bromite.chromium"], serial=serial)
    url = f"http://127.0.0.1:{port}/"
    run_adb([
        "shell", "am", "start", "-n",
        "org.bromite.chromium/org.chromium.chrome.browser.ChromeTabbedActivity",
        "-a", "android.intent.action.VIEW", "-d", url,
    ], serial=serial)
    # Chromium grants the Fullscreen API only after a user gesture. An ADB touch
    # is a real touch event on the Q60 and switches the passive dashboard into
    # immersive content mode without needing any proprietary Android package.
    time.sleep(0.45)
    run_adb(["shell", "input", "tap", "360", "640"], serial=serial)
    return url


def restore_q60_native_screen(serial: Optional[str] = None) -> None:
    """Return the Q60 to the factory-installed THICC app after using the dashboard."""
    serial = require_q60_display(serial)
    result = run_adb(["shell", "monkey", "-p", "com.companyname.thiccapp", "1"], serial=serial)
    if "Events injected: 0" in result.stdout:
        raise ADBError("Não foi possível abrir o aplicativo nativo do Q60.")


def list_q60_serial_ports() -> List[Path]:
    configured = os.environ.get("HYTE_CONTROL_Q60_PORT")
    if configured:
        return [Path(configured)]
    ports: List[Path] = []
    by_id = Path("/dev/serial/by-id")
    if by_id.exists():
        ports.extend(sorted(path.resolve() for path in by_id.glob("*HYTE*Q60*")))
    # The Q60 exposes a single ACM CDC device. Keep this fallback narrow enough
    # not to accidentally write to arbitrary serial equipment.
    for candidate in sorted(Path("/dev").glob("ttyACM*")):
        if candidate not in ports:
            ports.append(candidate)
    return ports


def q60_serial_port() -> Path:
    ports = list_q60_serial_ports()
    if not ports:
        raise NexusLinuxError("Controlador CDC do THICC Q60 não encontrado em /dev/ttyACM*.")
    return ports[0]


def voltage_from_sensor_bytes(high: int, low: int) -> float:
    return 3.3 * ((high * 100) + low) / 4096


def temperature_from_voltage(voltage: float) -> int:
    return min(THERMISTOR_VOLTAGES, key=lambda temp: abs(THERMISTOR_VOLTAGES[temp] - voltage))


def temperature_to_sensor_bytes(temperature: int) -> tuple[int, int]:
    if temperature not in THERMISTOR_VOLTAGES:
        raise ValueError("A temperatura da curva deve ficar entre 1 e 75 °C.")
    voltage = THERMISTOR_VOLTAGES[temperature]
    return int(voltage * 10), int(voltage * 1000) % 100


def _rpm_from_period(high: int, low: int, divisor: float = 1.0) -> Optional[int]:
    denominator = high + low / 100
    if denominator <= 0:
        return None
    return round((60 * 1000 / denominator) / 4 / divisor)


class Q60Serial:
    """Small, dependency-free implementation of HYTE's public CDC protocol."""

    def __init__(self, port: Optional[Path | str] = None, timeout: float = 0.8):
        self.port = Path(port) if port else q60_serial_port()
        self.timeout = timeout
        self._fd: Optional[int] = None
        self._lock = threading.RLock()

    def __enter__(self) -> "Q60Serial":
        try:
            self._fd = os.open(str(self.port), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except PermissionError as exc:
            raise Q60PermissionError(
                f"Sem permissão para {self.port}. Adicione o usuário ao grupo 'uucp' ou instale a regra udev do projeto."
            ) from exc
        except OSError as exc:
            raise NexusLinuxError(f"Não foi possível abrir {self.port}: {exc}") from exc
        try:
            attributes = termios.tcgetattr(self._fd)
            attributes[0] = 0
            attributes[1] = 0
            attributes[2] = termios.CS8 | termios.CLOCAL | termios.CREAD
            attributes[3] = 0
            attributes[4] = getattr(termios, "B115200", 4098)
            attributes[5] = getattr(termios, "B115200", 4098)
            attributes[6][termios.VMIN] = 0
            attributes[6][termios.VTIME] = 0
            termios.tcsetattr(self._fd, termios.TCSANOW, attributes)
            termios.tcflush(self._fd, termios.TCIOFLUSH)
        except termios.error as exc:
            self.close()
            raise NexusLinuxError(f"Não foi possível configurar a porta Q60: {exc}") from exc
        return self

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        self.close()

    def _require_open(self) -> int:
        if self._fd is None:
            raise NexusLinuxError("A porta Q60 não está aberta.")
        return self._fd

    def write(self, payload: bytes) -> None:
        fd = self._require_open()
        with self._lock:
            termios.tcflush(fd, termios.TCIFLUSH)
            total = 0
            while total < len(payload):
                try:
                    total += os.write(fd, payload[total:])
                except BlockingIOError:
                    select.select([], [fd], [], self.timeout)
            termios.tcdrain(fd)

    def exchange(self, payload: bytes, response_length: int, settle: float = 0.05) -> bytes:
        self.write(payload)
        if settle:
            time.sleep(settle)
        fd = self._require_open()
        data = bytearray()
        deadline = time.monotonic() + self.timeout
        while len(data) < response_length and time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                break
            try:
                chunk = os.read(fd, response_length - len(data))
            except BlockingIOError:
                continue
            if chunk:
                data.extend(chunk)
        if len(data) != response_length:
            raise Q60ProtocolError(
                f"Resposta Q60 incompleta: recebido(s) {len(data)} de {response_length} byte(s)."
            )
        return bytes(data)

    @staticmethod
    def _validate_response(response: bytes, prefix: bytes) -> None:
        if not response.startswith(prefix):
            received = response[:8].hex(" ")
            raise Q60ProtocolError(f"Resposta Q60 inesperada ({received}).")

    def firmware_version(self) -> Dict[str, int | str]:
        response = self.exchange(b"\xff\xdd\x02", 8)
        self._validate_response(response, b"\xff\xdd\x02")
        return {
            "major": response[4], "minor": response[5], "patch": response[6], "hardware": response[7],
            "text": f"{response[4]}.{response[5]}.{response[6]} (HW {response[7]})",
        }

    def status(self) -> Dict[str, Any]:
        response = self.exchange(b"\xff\xcc\x01\x00", 14)
        self._validate_response(response, b"\xff\xcc\x00")
        liquid_in_voltage = voltage_from_sensor_bytes(response[5], response[6])
        liquid_out_voltage = voltage_from_sensor_bytes(response[7], response[8])
        # Firmware describes the period as (byte9*100 + byte10)/10.
        period = (response[9] * 100 + response[10]) / 10
        pump_rpm = round(60 * 1000 / (period * 4)) if period > 0 else None
        return {
            "liquid_in_c": temperature_from_voltage(liquid_in_voltage),
            "liquid_out_c": temperature_from_voltage(liquid_out_voltage),
            "liquid_in_voltage": round(liquid_in_voltage, 3),
            "liquid_out_voltage": round(liquid_out_voltage, 3),
            "pump_rpm": pump_rpm,
            "fan_direction": FAN_DIRECTIONS.get(response[11], f"desconhecido ({response[11]})"),
            "mode": COOLING_MODES.get(response[12], f"desconhecido ({response[12]})"),
            "warning": WARNINGS.get(response[13], f"desconhecido ({response[13]})"),
            "raw": list(response),
        }

    def channel_info(self, channel: int) -> List[Dict[str, Any]]:
        if channel not in (1, 2):
            raise ValueError("O canal Nexus deve ser 1 (Type-C) ou 2 (Type-M).")
        response = self.exchange(bytes((0xFF, 0xCC, 0x01, channel)), 240)
        self._validate_response(response, b"\xff\xcc")
        devices: List[Dict[str, Any]] = []
        for slot in range(19):
            offset = slot * 12
            count, device_type = response[offset + 2], response[offset + 3]
            if count <= 0:
                continue
            device: Dict[str, Any] = {
                "index": count,
                "slot": slot,
                "type_id": device_type,
                "type": DEVICE_TYPES.get(device_type, f"desconhecido ({device_type})"),
                "orientation": FAN_ORIENTATIONS.get(response[offset + 10], "n/a"),
                "touch": response[offset + 11] == 0,
            }
            if device_type == 0x04:  # FP12 Duo
                device["fan_rpm"] = [
                    _rpm_from_period(response[offset + 8], response[offset + 9], 10),
                    _rpm_from_period(response[offset + 4], response[offset + 5], 10),
                ]
                voltage = voltage_from_sensor_bytes(response[offset + 6], response[offset + 7])
                device["temperature_c"] = temperature_from_voltage(voltage)
                device["led_count"] = 0
            elif device_type == 0x05:  # FP12 Trio encodes speed directly
                device["fan_rpm"] = [
                    (response[offset + 8] % 10) * 1000 + response[offset + 9] * 10,
                    (response[offset + 4] % 10) * 1000 + response[offset + 5] * 10,
                    (response[offset + 10] % 10) * 1000 + response[offset + 11] * 10,
                ]
                voltage = voltage_from_sensor_bytes(response[offset + 6], response[offset + 7])
                device["temperature_c"] = temperature_from_voltage(voltage)
                device["led_count"] = 0
            else:
                device["hardware_version"] = response[offset + 4]
                device["led_count"] = response[offset + 5]
                voltage = voltage_from_sensor_bytes(response[offset + 6], response[offset + 7])
                device["temperature_c"] = temperature_from_voltage(voltage)
                device["fan_rpm"] = _rpm_from_period(response[offset + 8], response[offset + 9])
            devices.append(device)
        return devices

    def all_channels(self) -> Dict[str, List[Dict[str, Any]]]:
        return {"port1": self.channel_info(1), "port2": self.channel_info(2)}

    def set_cooling_mode(self, mode: str) -> None:
        reverse = {value: key for key, value in COOLING_MODES.items()}
        if mode not in reverse:
            raise ValueError("Modo deve ser software, motherboard ou temperatura.")
        self.write(bytes((0xFF, 0xCC, 0x02, 0x00, reverse[mode])) + b"\x00" * 7)

    def set_pump_percent(self, percent: int) -> None:
        if not 0 <= percent <= 100:
            raise ValueError("A velocidade da bomba deve ficar entre 0 e 100.")
        self.set_cooling_mode("software")
        self.write(bytes((0xFF, 0xCC, 0x02, 0x00, 0x00, percent, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00)))

    def set_fans_percent(self, percent: int, channel: int = 2, device_count: Optional[int] = None) -> int:
        if not 0 <= percent <= 100:
            raise ValueError("A velocidade das fans deve ficar entre 0 e 100.")
        if channel not in (1, 2):
            raise ValueError("O canal Nexus deve ser 1 ou 2.")
        if device_count is None:
            device_count = len(self.channel_info(channel))
        if device_count < 1:
            raise NexusLinuxError(f"Nenhuma fan/dispositivo detectado no canal {channel}.")
        self.set_cooling_mode("software")
        payload = bytearray((0xFF, 0xCC, 0x02, channel))
        for index in range(1, device_count + 1):
            payload.extend((index, 0x00, percent, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00))
        self.write(bytes(payload))
        return device_count

    def set_default_curve(self, mode: str, pumps: Sequence[int], fans: Sequence[int], temperatures: Sequence[int]) -> None:
        reverse = {value: key for key, value in DEFAULT_COOLING_MODES.items()}
        if mode not in reverse:
            raise ValueError("Modo padrão deve ser motherboard ou temperatura.")
        if len(pumps) != 3 or len(fans) != 3 or len(temperatures) != 3:
            raise ValueError("A curva exige três valores para bomba, fans e temperaturas.")
        values = [*pumps, *fans]
        if any(not 0 <= value <= 100 for value in values):
            raise ValueError("Percentuais da curva devem ficar entre 0 e 100.")
        payload = bytearray((0xFF, 0xCC, 0x03, 0x00, reverse[mode], *values))
        for temperature in temperatures:
            payload.extend(temperature_to_sensor_bytes(temperature))
        payload.append(0x01)
        self.write(bytes(payload))

    def default_curve(self) -> Dict[str, Any]:
        response = self.exchange(b"\xff\xcc\x04\x00", 17)
        self._validate_response(response, b"\xff\xcc\x04\x00")
        temperatures = []
        for offset in (11, 13, 15):
            temperatures.append(temperature_from_voltage(voltage_from_sensor_bytes(response[offset], response[offset + 1])))
        return {
            "mode": DEFAULT_COOLING_MODES.get(response[4], f"desconhecido ({response[4]})"),
            "pumps": list(response[5:8]),
            "fans": list(response[8:11]),
            "temperatures": temperatures,
        }

    def set_rgb(self, channel: int, led_count: int, color: str) -> None:
        if channel not in (1, 2, 3, 4):
            raise ValueError("O canal RGB deve ficar entre 1 e 4.")
        if led_count < 1 or led_count > 249:
            raise ValueError("A quantidade de LEDs deve ficar entre 1 e 249.")
        red, green, blue = color_to_rgb(color)
        payload = bytearray((0xFF, 0xEE, 0x01, channel, led_count >> 8, led_count & 0xFF, 0x00))
        payload.extend((green, red, blue) * led_count)
        # The Q60 firmware requires a 90-byte packet for the 4-LED logo.
        if channel == 4 and len(payload) < 90:
            payload.extend(b"\x00" * (90 - len(payload)))
        self.write(bytes(payload))

    def set_all_rgb(self, color: str, include_ports: bool = True) -> Dict[str, int]:
        counts = {"lcd": 42, "logo": 4}
        if include_ports:
            channels = self.all_channels()
            for channel, devices in ((1, channels["port1"]), (2, channels["port2"])):
                led_count = sum(int(device.get("led_count") or 0) for device in devices)
                if led_count:
                    self.set_rgb(channel, led_count, color)
                    counts[f"port{channel}"] = led_count
        self.set_rgb(3, 42, color)
        self.set_rgb(4, 4, color)
        return counts


class Q60Keepalive:
    """Keeps Q60 software mode alive; firmware reverts after five seconds otherwise."""

    def __init__(self, port: Optional[Path | str] = None, interval: float = 2.0):
        self.port = port
        self.interval = max(0.5, interval)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.latest: Optional[Dict[str, Any]] = None
        self.last_error: Optional[str] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="q60-keepalive", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with Q60Serial(self.port) as controller:
                    self.latest = controller.status()
                    self.last_error = None
            except NexusLinuxError as exc:
                self.last_error = str(exc)
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 1)
            self._thread = None


def q60_status() -> Dict[str, Any]:
    with Q60Serial() as controller:
        status = controller.status()
        status["firmware"] = controller.firmware_version()
        status["channels"] = controller.all_channels()
        return status


def q60_diagnostics() -> Dict[str, Any]:
    port: Optional[Path]
    try:
        port = q60_serial_port()
    except NexusLinuxError:
        port = None
    display = find_q60_display()
    return {
        "serial_port": str(port) if port else None,
        "serial_access": bool(port and os.access(port, os.R_OK | os.W_OK)),
        "adb": find_adb(),
        "display": display,
        "display_connected": bool(display and display.get("state") == "device"),
    }


def _sensor_readings() -> List[Dict[str, Any]]:
    try:
        result = _run(["sensors"])
    except FileNotFoundError:
        return []
    if result.returncode != 0:
        return []
    readings: List[Dict[str, Any]] = []
    for line in result.stdout.splitlines():
        if ":" not in line:
            continue
        label, value = line.split(":", 1)
        number = re.search(r"[-+]?\d+(?:\.\d+)?", value)
        if not number:
            continue
        lower = label.lower()
        if "temp" not in lower and "package" not in lower and "fan" not in lower and "edge" not in lower:
            continue
        readings.append({"name": label.strip(), "value": float(number.group()), "unit": "rpm" if "fan" in lower else "°C"})
    return readings


def _memory_percent() -> Optional[int]:
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, value = line.split(":", 1)
            values[key] = int(value.strip().split()[0])
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", 0)
        return round((total - available) * 100 / total) if total else None
    except (OSError, ValueError):
        return None


def system_metrics() -> Dict[str, Any]:
    readings = _sensor_readings()
    temperature_readings = [reading for reading in readings if reading["unit"] == "°C"]
    cpu_candidates = [reading for reading in temperature_readings if any(token in reading["name"].lower() for token in ("package", "cpu", "k10", "core"))]
    gpu_candidates = [reading for reading in temperature_readings if any(token in reading["name"].lower() for token in ("gpu", "edge", "amdgpu", "nvidia"))]
    gpu: Dict[str, Any] = {}
    if shutil.which("nvidia-smi"):
        result = _run(["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu", "--format=csv,noheader,nounits"])
        if result.returncode == 0 and result.stdout.strip():
            pieces = [item.strip() for item in result.stdout.splitlines()[0].split(",")]
            if len(pieces) == 2 and all(item.isdigit() for item in pieces):
                gpu = {"temperature_c": int(pieces[0]), "usage_percent": int(pieces[1])}
    if not gpu and gpu_candidates:
        gpu["temperature_c"] = round(max(item["value"] for item in gpu_candidates), 1)
    return {
        "time": datetime.now().strftime("%H:%M"),
        "date": datetime.now().strftime("%d/%m/%Y"),
        "cpu_temperature_c": round(max(item["value"] for item in cpu_candidates), 1) if cpu_candidates else None,
        "gpu": gpu,
        "memory_percent": _memory_percent(),
        "load_1m": round(os.getloadavg()[0], 2),
        "readings": readings,
    }


DEFAULT_DISPLAY_CONFIG: Dict[str, Any] = {
    "mode": "sensors",
    "title": "HYTE CONTROL",
    "background": "10131A",
    "accent": "00AAFF",
    "media": [],
    "interval_seconds": 8,
}


def _ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)


def load_display_config() -> Dict[str, Any]:
    _ensure_data_dirs()
    config = dict(DEFAULT_DISPLAY_CONFIG)
    if not DISPLAY_CONFIG_PATH.exists():
        return config
    try:
        loaded = json.loads(DISPLAY_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return config
    if isinstance(loaded, dict):
        config.update({key: value for key, value in loaded.items() if key in DEFAULT_DISPLAY_CONFIG})
    return validate_display_config(config)


def validate_display_config(config: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(DEFAULT_DISPLAY_CONFIG)
    result.update(config)
    if result["mode"] not in {"sensors", "image", "video", "gallery", "mirror"}:
        raise ValueError("Modo de tela inválido.")
    result["title"] = str(result["title"])[:80] or DEFAULT_DISPLAY_CONFIG["title"]
    result["background"] = validate_color(str(result["background"]))
    result["accent"] = validate_color(str(result["accent"]))
    if not isinstance(result["media"], list):
        raise ValueError("A lista de mídia é inválida.")
    result["media"] = [safe_filename(str(item)) for item in result["media"]]
    result["interval_seconds"] = max(1, min(3600, int(result["interval_seconds"])))
    return result


def save_display_config(config: Dict[str, Any]) -> Dict[str, Any]:
    clean = validate_display_config(config)
    _ensure_data_dirs()
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=DATA_DIR, delete=False) as handle:
        json.dump(clean, handle, ensure_ascii=False, indent=2)
        temporary = Path(handle.name)
    temporary.replace(DISPLAY_CONFIG_PATH)
    return clean


def update_display_config(**changes: Any) -> Dict[str, Any]:
    config = load_display_config()
    config.update(changes)
    return save_display_config(config)


def add_media(source: Path | str, *, transcode: bool = False) -> str:
    """Copy a user asset into the local dashboard library and select no mode yet."""
    source_path = Path(source).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Arquivo de mídia não encontrado: {source_path}")
    _ensure_data_dirs()
    destination = MEDIA_DIR / safe_filename(source_path.name)
    if source_path != destination:
        shutil.copy2(source_path, destination)
    if transcode and destination.suffix.lower() not in {".mp4", ".webm", ".gif", ".png", ".jpg", ".jpeg", ".webp"}:
        if not shutil.which("ffmpeg"):
            raise NexusLinuxError("ffmpeg não está instalado para converter este arquivo.")
        converted = destination.with_suffix(".mp4")
        result = _run([
            "ffmpeg", "-y", "-i", str(destination), "-vf", "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(converted),
        ], timeout=600)
        if result.returncode != 0:
            raise NexusLinuxError(_error_from_result(result, "ffmpeg não conseguiu converter a mídia."))
        destination.unlink(missing_ok=True)
        destination = converted
    return destination.name


def display_media_mode(filename: str, mode: Optional[str] = None) -> Dict[str, Any]:
    filename = safe_filename(filename)
    if not (MEDIA_DIR / filename).is_file():
        raise FileNotFoundError(f"Mídia não encontrada na biblioteca: {filename}")
    guessed, _ = mimetypes.guess_type(filename)
    selected_mode = mode or ("video" if guessed and guessed.startswith("video/") else "image")
    return update_display_config(mode=selected_mode, media=[filename])


def display_gallery_mode(filenames: Iterable[str], interval_seconds: int = 8) -> Dict[str, Any]:
    files = [safe_filename(name) for name in filenames]
    if not files:
        raise ValueError("Selecione ao menos uma mídia para a galeria.")
    missing = [name for name in files if not (MEDIA_DIR / name).is_file()]
    if missing:
        raise FileNotFoundError("Mídias ausentes: " + ", ".join(missing))
    return update_display_config(mode="gallery", media=files, interval_seconds=interval_seconds)


class CachedQ60Status:
    def __init__(self, ttl: float = 2.5):
        self.ttl = ttl
        self._last_at = 0.0
        self._last: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def get(self) -> Dict[str, Any]:
        with self._lock:
            if time.monotonic() - self._last_at < self.ttl:
                return dict(self._last)
            try:
                status = q60_status()
                self._last = {"available": True, **status}
            except NexusLinuxError as exc:
                self._last = {"available": False, "error": str(exc)}
            self._last_at = time.monotonic()
            return dict(self._last)


DASHBOARD_HTML = r"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>HYTE Control Linux</title><style>
:root{--bg:#10131A;--accent:#00AAFF;--fg:#F5F9FF;--muted:#A9B5C5}*{box-sizing:border-box}html,body{width:100%;height:100%;margin:0;overflow:hidden;background:var(--bg);color:var(--fg);font-family:Arial,sans-serif}#app{height:100%;position:relative}.frame{height:100%;padding:58px 46px;display:flex;flex-direction:column;gap:24px;background:radial-gradient(circle at 92% 6%,color-mix(in srgb,var(--accent) 30%,transparent),transparent 28%),var(--bg)}.eyebrow{letter-spacing:.2em;color:var(--accent);font-size:18px;font-weight:700}.title{font-size:50px;line-height:1.05;font-weight:800;max-width:80%;overflow:hidden;text-overflow:ellipsis}.time{font-size:140px;line-height:.85;font-weight:800;letter-spacing:-.06em}.date{font-size:27px;color:var(--muted)}.cards{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:auto}.card{border:2px solid color-mix(in srgb,var(--accent) 45%,transparent);border-radius:20px;padding:21px;background:rgba(0,0,0,.18)}.label{color:var(--muted);font-size:18px}.value{font-size:42px;font-weight:700;margin-top:8px}.sub{color:var(--accent);font-size:17px;margin-top:6px}.media{height:100%;width:100%;object-fit:cover;background:#000}.gallery-label{position:absolute;bottom:32px;left:36px;background:#0009;padding:9px 14px;border-radius:12px;font-size:16px}.error{padding:40px;font-size:28px;color:#ff8793}.mirror{height:100%;width:100%;object-fit:cover}.q60{font-size:19px;color:var(--muted);margin-top:auto}.q60 b{color:var(--fg)}
</style></head><body><div id="app"></div><script>
const app=document.getElementById('app');let currentMedia=0;let config=null;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function mediaUrl(n){return '/media/'+encodeURIComponent(n)}
function renderSensors(status){let m=status.metrics||{},q=status.q60||{};let cpu=m.cpu_temperature_c==null?'--':m.cpu_temperature_c+'°C';let gpu=m.gpu?.temperature_c==null?'--':m.gpu.temperature_c+'°C';let pump=q.available&&q.pump_rpm?q.pump_rpm+' RPM':'--';app.innerHTML=`<main class="frame"><div class="eyebrow">SISTEMA · HYTE CONTROL LINUX</div><div class="title">${esc(config.title)}</div><div class="time">${esc(m.time||'--:--')}</div><div class="date">${esc(m.date||'')}</div><section class="cards"><div class="card"><div class="label">CPU</div><div class="value">${cpu}</div><div class="sub">Carga ${esc(m.load_1m??'--')}</div></div><div class="card"><div class="label">GPU</div><div class="value">${gpu}</div><div class="sub">${m.gpu?.usage_percent==null?'':m.gpu.usage_percent+'% de uso'}</div></div><div class="card"><div class="label">Memória</div><div class="value">${m.memory_percent==null?'--':m.memory_percent+'%'}</div></div><div class="card"><div class="label">Bomba Q60</div><div class="value">${pump}</div><div class="sub">${q.available?esc(q.mode||''):'sem acesso serial'}</div></div></section><div class="q60">${q.available?`Líquido <b>${q.liquid_out_c??'--'}°C</b> · ${esc(q.warning||'')}`:esc(q.error||'')}</div></main>`}
function renderMedia(){let media=config.media||[];if(!media.length){app.innerHTML='<div class="error">Nenhuma mídia selecionada.</div>';return}let name=media[currentMedia%media.length],url=mediaUrl(name),video=config.mode==='video';app.innerHTML=video?`<video class="media" src="${url}" autoplay muted loop playsinline></video>`:`<img class="media" src="${url}" alt="mídia">${config.mode==='gallery'?'<div class="gallery-label">GALERIA</div>':''}`;if(config.mode==='gallery'&&media.length>1)setTimeout(()=>{currentMedia++;renderMedia()},config.interval_seconds*1000)}
function renderMirror(){app.innerHTML='<img class="mirror" src="/api/mirror?'+Date.now()+'" alt="espelhamento">';setTimeout(renderMirror,1200)}
async function refresh(){try{let r=await fetch('/api/status',{cache:'no-store'});let data=await r.json();config=data.config;document.documentElement.style.setProperty('--bg','#'+config.background);document.documentElement.style.setProperty('--accent','#'+config.accent);if(config.mode==='sensors')renderSensors(data);else if(config.mode==='mirror')renderMirror();else renderMedia()}catch(e){app.innerHTML='<div class="error">Falha de comunicação com o HYTE Control.</div>'}}
function fullscreen(){if(!document.fullscreenElement&&document.documentElement.requestFullscreen)document.documentElement.requestFullscreen().catch(()=>{})}
document.addEventListener('click',fullscreen,{passive:true});
refresh();setInterval(()=>{if(config?.mode==='sensors')refresh()},1000);
</script></body></html>"""


class NexusDashboardServer:
    """Local media/sensor dashboard consumed by the Android display over ADB reverse."""

    def __init__(self, port: int = 8765):
        self.port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._status = CachedQ60Status()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _handler_class(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, data: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_file(self, path: Path) -> None:
                if not path.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                mime, _ = mimetypes.guess_type(path.name)
                content = path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/":
                    body = DASHBOARD_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if parsed.path == "/api/status":
                    self._send_json({"config": load_display_config(), "metrics": system_metrics(), "q60": outer._status.get()})
                    return
                if parsed.path == "/api/config":
                    self._send_json(load_display_config())
                    return
                if parsed.path == "/api/media":
                    _ensure_data_dirs()
                    self._send_json({"media": [path.name for path in sorted(MEDIA_DIR.iterdir()) if path.is_file()]})
                    return
                if parsed.path == "/api/mirror":
                    mirror = MEDIA_DIR / "mirror.png"
                    if not mirror.exists():
                        self.send_error(HTTPStatus.NOT_FOUND, "Nenhuma captura de espelhamento disponível.")
                        return
                    self._send_file(mirror)
                    return
                if parsed.path.startswith("/media/"):
                    filename = safe_filename(unquote(parsed.path.removeprefix("/media/")))
                    self._send_file(MEDIA_DIR / filename)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                if urlparse(self.path).path != "/api/config":
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    self._send_json(save_display_config(data))
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

            def log_message(self, _format: str, *_args: Any) -> None:
                return

        return Handler

    def start(self) -> int:
        if self.running:
            return self.port
        try:
            self._server = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler_class())
        except OSError as exc:
            raise NexusLinuxError(f"Não foi possível iniciar o servidor de tela na porta {self.port}: {exc}") from exc
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, name="hyte-display-server", daemon=True)
        self._thread.start()
        return self.port

    def serve_forever(self) -> None:
        self.start()
        assert self._thread is not None
        try:
            self._thread.join()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._thread = None
