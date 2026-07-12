#!/usr/bin/env python3
import argparse
import html
import json
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

import nexus_linux as nexus

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
HWMON_ROOT = Path("/sys/class/hwmon")
SCREEN_OUTPUT_DIR = ROOT / "screens"


def build_common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--dry-run", action="store_true", help="Mostra o que seria enviado ao OpenRGB sem executar")
    return parser


def normalize_profile_name(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    mapping = {
        "jogo": "jogo",
        "game": "jogo",
        "filme": "filme",
        "movie": "filme",
        "silencio": "silencio",
        "silent": "silencio",
        "quiet": "silencio",
    }
    normalized = unicodedata.normalize("NFKD", name.strip().lower())
    lowered = "".join(char for char in normalized if not unicodedata.combining(char))
    lowered = lowered.replace("-", "").replace("_", "")
    return mapping.get(lowered, lowered)


def load_config(path: Optional[str]) -> dict:
    config_path = Path(path) if path else DEFAULT_CONFIG
    if not config_path.exists():
        return {
            "device": "HYTE THICC Q60",
            "profiles": {
                "silencio": {"color": "00FF00", "brightness": 30, "fan_speed": 30},
                "filme": {"color": "00AAFF", "brightness": 60, "fan_speed": 60},
                "jogo": {"color": "FF0000", "brightness": 100, "fan_speed": 100},
            },
            "thresholds": {"silencio": 45, "filme": 65, "jogo": 80},
            "fan_command": "",
        }

    with config_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def read_sensors() -> List[tuple[str, Optional[float]]]:
    result = subprocess.run(["sensors"], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []

    readings: List[tuple[str, Optional[float]]] = []
    for line in result.stdout.splitlines():
        if not line.strip() or line.startswith("Adapter"):
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if "temp" in key.lower() or "fan" in key.lower():
            token = value.strip().split()[0]
            try:
                readings.append((key, float(token)))
            except ValueError:
                continue
    return readings


def run_command(command: List[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False)


def parse_lsusb_devices(output: str) -> List[Dict[str, str]]:
    devices: List[Dict[str, str]] = []
    pattern = re.compile(r"^Bus\s+(\d+)\s+Device\s+(\d+):\s+ID\s+([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\s+(.+)$")
    for line in output.splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        devices.append({
            "bus": match.group(1),
            "device": match.group(2),
            "vid": match.group(3).lower(),
            "pid": match.group(4).lower(),
            "name": match.group(5).strip(),
        })
    return devices


def list_usb_devices() -> List[Dict[str, str]]:
    result = run_command(["lsusb"])
    if result.returncode != 0:
        return []
    return parse_lsusb_devices(result.stdout)


def list_lcd_candidates() -> List[Dict[str, str]]:
    keywords = ("lcd", "display", "screen", "hyte q60")
    candidates = []
    for device in list_usb_devices():
        name = device["name"].lower()
        if any(keyword in name for keyword in keywords):
            candidates.append(device)
    return candidates


def parse_xrandr_outputs(output: str) -> List[Dict[str, Any]]:
    """Extract connected desktop outputs from ``xrandr --query`` output."""
    displays: List[Dict[str, Any]] = []
    pattern = re.compile(
        r"^(\S+)\s+connected(?:\s+primary)?(?:\s+(\d+)x(\d+)\+(\d+)\+(\d+))?"
    )
    for line in output.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        width, height, x, y = match.groups()[1:]
        displays.append({
            "id": match.group(1),
            "kind": "desktop",
            "width": int(width) if width else None,
            "height": int(height) if height else None,
            "x": int(x) if x else None,
            "y": int(y) if y else None,
        })
    return displays


def list_desktop_displays() -> List[Dict[str, Any]]:
    """List graphical outputs without assuming X11 is available."""
    if shutil.which("xrandr"):
        result = run_command(["xrandr", "--query"])
        if result.returncode == 0:
            displays = parse_xrandr_outputs(result.stdout)
            if displays:
                return displays

    # DRM is also useful in Wayland sessions: it identifies physically connected
    # panels even though compositors do not expose their geometry to xrandr.
    displays = []
    drm_root = Path("/sys/class/drm")
    if drm_root.exists():
        for connector in sorted(drm_root.glob("card*-*")):
            if read_text(connector / "status") != "connected":
                continue
            mode = (read_text(connector / "modes") or "").splitlines()
            width = height = None
            if mode and "x" in mode[0]:
                parts = mode[0].split("x", 1)
                if parts[0].isdigit() and parts[1].isdigit():
                    width, height = int(parts[0]), int(parts[1])
            displays.append({"id": connector.name.split("-", 1)[1], "kind": "desktop", "width": width, "height": height, "x": None, "y": None})
    return displays


def list_screen_targets() -> List[Dict[str, Any]]:
    """Return every discoverable desktop output plus USB LCD candidates."""
    targets = list_desktop_displays()
    for lcd in list_lcd_candidates():
        targets.append({
            "id": f"usb-{lcd['bus']}-{lcd['device']}", "kind": "usb-lcd", "width": None,
            "height": None, "x": None, "y": None, "name": lcd["name"],
            "usb": f"{lcd['vid']}:{lcd['pid']}",
        })
    for device in list_adb_displays():
        targets.append(device)
    return targets


def list_adb_displays() -> List[Dict[str, Any]]:
    """Discover Android/embedded displays (including devices exposed through ADB)."""
    devices = []
    for device in nexus.list_adb_devices():
        if device.get("state") != "device":
            continue
        name = device.get("model", "Android/ADB display").replace("_", " ")
        is_q60 = "q60" in " ".join(device.values()).lower()
        devices.append({
            "id": device["serial"], "kind": "q60-display" if is_q60 else "adb-display",
            "width": 720 if is_q60 else None, "height": 1280 if is_q60 else None,
            "x": None, "y": None, "name": name,
        })
    return devices


def safe_screen_name(value: str) -> str:
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value.strip()).strip(".-")
    return name or "screen"


def validate_hex_color(value: str) -> str:
    value = value.strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ValueError("A cor deve ter 6 dígitos hexadecimais, por exemplo 00AAFF.")
    return value.upper()


def create_screen_theme(name: str, title: str, background: str, accent: str, width: int, height: int,
                        output_dir: Path = SCREEN_OUTPUT_DIR) -> Path:
    """Create a portable SVG screen layout usable as wallpaper or LCD asset."""
    if width < 64 or height < 64:
        raise ValueError("A resolução mínima é 64x64.")
    background, accent = validate_hex_color(background), validate_hex_color(accent)
    output_dir.mkdir(parents=True, exist_ok=True)
    filename = safe_screen_name(name) + ".svg"
    path = output_dir / filename
    safe_title = html.escape(title or "HYTE CONTROL")
    font_size = max(18, width // 12)
    small_size = max(12, width // 28)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
  <rect width="100%" height="100%" fill="#{background}"/>
  <rect x="0" y="0" width="{max(8, width // 40)}" height="{height}" fill="#{accent}"/>
  <circle cx="{width - width // 7}" cy="{height // 5}" r="{max(8, width // 24)}" fill="#{accent}" opacity=".9"/>
  <text x="{width // 10}" y="{height // 3}" fill="#FFFFFF" font-family="sans-serif" font-size="{font_size}" font-weight="bold">{safe_title}</text>
  <text x="{width // 10}" y="{height // 3 + small_size * 2}" fill="#{accent}" font-family="sans-serif" font-size="{small_size}">PERSONALIZADO • HYTE CONTROL</text>
  <path d="M {width // 10} {height * 3 // 4} H {width * 9 // 10}" stroke="#{accent}" stroke-width="{max(3, width // 100)}" opacity=".75"/>
</svg>\n'''
    path.write_text(svg, encoding="utf-8")
    return path


def capture_desktop(output: Path, geometry: Optional[tuple[int, int, int, int]] = None) -> None:
    """Capture a desktop frame using an installed, non-interactive Linux tool."""
    output.parent.mkdir(parents=True, exist_ok=True)
    if shutil.which("grim"):
        cmd = ["grim"]
        if geometry:
            x, y, width, height = geometry
            cmd += ["-g", f"{x},{y} {width}x{height}"]
        cmd.append(str(output))
    elif shutil.which("gnome-screenshot") and geometry is None:
        cmd = ["gnome-screenshot", "-f", str(output)]
    elif shutil.which("scrot") and geometry is None:
        cmd = ["scrot", str(output)]
    elif shutil.which("import") and geometry is None:
        cmd = ["import", "-window", "root", str(output)]
    else:
        # GTK gives X11 sessions a dependency-free fallback when this project is
        # already being used with its graphical interface.
        try:
            import gi
            gi.require_version("Gdk", "3.0")
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gdk, Gtk
            initialized = Gtk.init_check()
            can_start = initialized[0] if isinstance(initialized, tuple) else bool(initialized)
            root = Gdk.get_default_root_window() if can_start else None
            if root is None:
                raise RuntimeError("não há sessão gráfica GTK disponível")
            if geometry:
                x, y, width, height = geometry
            else:
                x, y, width, height = root.get_geometry()
            pixbuf = Gdk.pixbuf_get_from_window(root, x, y, width, height)
            if pixbuf is None:
                raise RuntimeError("o compositor não permitiu a captura via GTK")
            pixbuf.savev(str(output), "png", [], [])
            return
        except (ImportError, ValueError, RuntimeError) as exc:
            raise RuntimeError(
                "Nenhum capturador compatível foi encontrado ou autorizado. Instale grim (Wayland), "
                "gnome-screenshot, scrot ou ImageMagick. Detalhe: " + str(exc)
            ) from exc
    result = run_command(cmd)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "Falha ao capturar a tela.").strip())


def capture_all_screens(output_dir: Path = SCREEN_OUTPUT_DIR) -> List[Path]:
    """Capture every desktop output with known geometry, or one whole-desktop frame."""
    displays = [target for target in list_desktop_displays() if target.get("kind") == "desktop"]
    adb_displays = list_adb_displays()
    if not displays and not adb_displays:
        raise RuntimeError("Nenhuma tela de desktop ou display ADB foi detectado nesta sessão.")
    captured: List[Path] = []
    if displays:
        geometric = [d for d in displays if all(d.get(key) is not None for key in ("x", "y", "width", "height"))]
        if len(geometric) == len(displays) and shutil.which("grim"):
            for display in displays:
                path = output_dir / f"capture-{safe_screen_name(display['id'])}.png"
                capture_desktop(path, (display["x"], display["y"], display["width"], display["height"]))
                captured.append(path)
        else:
            path = output_dir / "capture-desktop.png"
            capture_desktop(path)
            captured.append(path)
    for display in adb_displays:
        adb_path = output_dir / f"capture-{safe_screen_name(display['id'])}.png"
        try:
            nexus.q60_screenshot(adb_path, serial=display["id"])
        except nexus.ADBError as exc:
            raise RuntimeError(f"Falha ao capturar {display['id']}: {exc}") from exc
        captured.append(adb_path)
    return captured


def get_openrgb_devices() -> List[Dict[str, Any]]:
    result = run_command(["openrgb", "--list-devices"])
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "OpenRGB failed").strip()
        raise RuntimeError(err)
    return parse_openrgb_devices(result.stdout)


def parse_openrgb_devices(output: str) -> List[Dict[str, Any]]:
    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for line in output.splitlines():
        header = re.match(r"^(\d+):\s+(.+)$", line)
        if header:
            current = {
                "index": int(header.group(1)),
                "name": header.group(2).strip(),
                "type": "",
                "description": "",
                "location": "",
                "modes": [],
                "zones": [],
            }
            devices.append(current)
            continue

        if current is None or ":" not in line:
            continue

        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "type":
            current["type"] = value
        elif key == "description":
            current["description"] = value
        elif key == "location":
            current["location"] = value
        elif key == "modes":
            current["modes"] = parse_openrgb_modes(value)
        elif key == "zones":
            current["zones"] = re.findall(r"'([^']+)'|(\S+)", value)
            current["zones"] = [quoted or plain for quoted, plain in current["zones"]]

    return devices


def parse_openrgb_modes(value: str) -> List[str]:
    clean = value.replace("[", "").replace("]", "")
    matches = re.findall(r"'([^']+)'|(\S+)", clean)
    return [quoted or plain for quoted, plain in matches]


def mode_supported(device: Dict[str, Any], mode: Optional[str]) -> bool:
    if not mode:
        return False
    return any(existing.lower() == mode.lower() for existing in device.get("modes", []))


def choose_mode(device: Dict[str, Any], requested: Optional[str]) -> Optional[str]:
    if requested and mode_supported(device, requested):
        return requested
    if requested:
        return None
    if mode_supported(device, "static"):
        return "static"
    return None


def read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def list_hwmon_fans(root: Path = HWMON_ROOT) -> List[Dict[str, str]]:
    fans: List[Dict[str, str]] = []
    if not root.exists():
        return fans

    for chip in sorted(root.glob("hwmon*")):
        chip_name = read_text(chip / "name") or chip.name
        fan_inputs = sorted(chip.glob("fan*_input"))
        pwm_outputs = {path.stem.replace("pwm", ""): path for path in chip.glob("pwm[0-9]*")}

        for fan_input in fan_inputs:
            channel = fan_input.stem.replace("fan", "").replace("_input", "")
            label = read_text(chip / f"fan{channel}_label") or f"fan{channel}"
            rpm = read_text(fan_input) or ""
            pwm = pwm_outputs.get(channel)
            fans.append({
                "chip": chip_name,
                "channel": channel,
                "label": label,
                "rpm": rpm,
                "pwm": str(pwm) if pwm else "",
            })

    return fans


def set_fan_pwm(pwm_path: str, value: int, dry_run: bool = False) -> None:
    path = Path(pwm_path)
    if not 0 <= value <= 255:
        raise ValueError("PWM deve ficar entre 0 e 255.")
    if path.name.startswith("pwm") is False:
        raise ValueError("Caminho PWM invalido.")
    print(f"$ write {value} > {path}")
    if dry_run:
        return
    path.write_text(str(value), encoding="utf-8")


def pick_temperature(readings: List[tuple[str, Optional[float]]]) -> Optional[float]:
    temps = [value for name, value in readings if value is not None and "temp" in name.lower()]
    return max(temps) if temps else None


def select_profile(temperature: Optional[float], config: dict, forced_profile: Optional[str] = None) -> Optional[dict]:
    if temperature is None:
        return None
    profiles = config.get("profiles", {})
    if forced_profile:
        profile_name = normalize_profile_name(forced_profile)
        return profiles.get(profile_name)
    thresholds = config.get("thresholds", {})
    if temperature >= float(thresholds.get("jogo", 80)):
        return profiles.get(normalize_profile_name("jogo"))
    if temperature >= float(thresholds.get("filme", 65)):
        return profiles.get(normalize_profile_name("filme"))
    return profiles.get(normalize_profile_name("silencio"))


def run_openrgb(args: List[str], dry_run: bool = False) -> None:
    cmd = ["openrgb"] + args
    print("$", shlex.join(cmd))
    if dry_run:
        return
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "OpenRGB failed").strip()
        sys.stderr.write(err + "\n")
        sys.stderr.write("O OpenRGB não conseguiu aplicar a mudança. Verifique se o backend do dispositivo está disponível.\n")
        raise SystemExit(result.returncode)
    if result.stdout:
        print(result.stdout, end="")


def run_fan_command(profile: Dict[str, Any], config: dict, dry_run: bool = False) -> None:
    command = profile.get("fan_command") or config.get("fan_command") or ""
    if not command:
        return
    command = command.format(profile=profile.get("name", ""), speed=profile.get("fan_speed", ""), brightness=profile.get("brightness", ""))
    print("$", command)
    if not dry_run:
        subprocess.run(command, shell=True, check=False)


def apply_profile(profile: Optional[Dict[str, Any]], config: dict, dry_run: bool = False) -> None:
    if not profile:
        print("Perfil não encontrado.")
        return
    device = config.get("device", "HYTE THICC Q60")
    run_openrgb(build_openrgb_args(device, color=profile.get("color"), mode=profile.get("mode"), brightness=profile.get("brightness")), dry_run)
    run_fan_command(profile, config, dry_run)


def build_openrgb_args(device: Optional[str], color: Optional[str] = None, mode: Optional[str] = None,
                      brightness: Optional[int] = None, speed: Optional[int] = None,
                      zone: Optional[int] = None) -> List[str]:
    args: List[str] = []
    if device:
        args += ["--device", device]
    if zone is not None:
        args += ["--zone", str(zone)]
    if mode:
        args += ["--mode", mode]
    if brightness is not None:
        args += ["--brightness", str(brightness)]
    if speed is not None:
        args += ["--speed", str(speed)]
    if color:
        args += ["--color", color]
    return args


def cmd_set(args: argparse.Namespace) -> None:
    run_openrgb(build_openrgb_args(args.device, color=args.color, brightness=args.brightness), args.dry_run)


def cmd_effect(args: argparse.Namespace) -> None:
    run_openrgb(build_openrgb_args(args.device, color=args.color, mode=args.mode, brightness=args.brightness, speed=args.speed, zone=args.zone), args.dry_run)


def cmd_list(args: argparse.Namespace) -> None:
    run_openrgb(["--list-devices"], args.dry_run)


def cmd_scan(args: argparse.Namespace) -> None:
    try:
        devices = get_openrgb_devices()
    except RuntimeError as exc:
        print(f"OpenRGB: falha ao detectar dispositivos: {exc}")
        devices = []

    print("RGB detectado:")
    if not devices:
        print("  Nenhum dispositivo RGB encontrado pelo OpenRGB.")
    for device in devices:
        modes = ", ".join(device.get("modes", [])) or "sem modos informados"
        zones = ", ".join(device.get("zones", [])) or "sem zonas informadas"
        print(f"  {device['index']}: {device['name']} ({device.get('type') or 'tipo desconhecido'})")
        print(f"     Local: {device.get('location') or 'desconhecido'}")
        print(f"     Modos: {modes}")
        print(f"     Zonas: {zones}")

    print("\nFans detectadas pelo Linux:")
    fans = list_hwmon_fans()
    if not fans:
        print("  Nenhuma fan exposta em /sys/class/hwmon.")
    for fan in fans:
        pwm = fan["pwm"] or "sem PWM gravavel detectado"
        print(f"  {fan['chip']} {fan['label']}: {fan['rpm']} RPM | PWM: {pwm}")

    print("\nTelas/LCD:")
    targets = list_screen_targets()
    if not targets:
        print("  Nenhuma tela candidata encontrada.")
    for target in targets:
        resolution = "?" if not target.get("width") else f"{target['width']}x{target['height']}"
        if target["kind"] == "desktop":
            print(f"  Desktop {target['id']}: {resolution}")
        else:
            print(f"  LCD USB {target.get('usb', '?')}: {target.get('name', target['id'])}")
    print("  Use 'screens', 'screen-capture' e 'screen-theme' para capturar e criar conteúdo personalizado.")


def cmd_rgb_all(args: argparse.Namespace) -> None:
    try:
        devices = get_openrgb_devices()
    except RuntimeError as exc:
        print(f"OpenRGB: falha ao detectar dispositivos: {exc}")
        raise SystemExit(1)

    if not devices:
        print("Nenhum dispositivo RGB encontrado pelo OpenRGB.")
        return

    for device in devices:
        mode = choose_mode(device, args.mode)
        if args.mode and mode is None:
            print(f"Ignorando modo '{args.mode}' em {device['name']}: modo nao suportado.")
        run_openrgb(build_openrgb_args(device["name"], color=args.color, mode=mode, brightness=args.brightness), args.dry_run)


def cmd_fans(args: argparse.Namespace) -> None:
    fans = list_hwmon_fans()
    if not fans:
        print("Nenhuma fan exposta em /sys/class/hwmon.")
        return
    for fan in fans:
        pwm = fan["pwm"] or "sem PWM gravavel detectado"
        print(f"{fan['chip']} {fan['label']}: {fan['rpm']} RPM | PWM: {pwm}")


def cmd_fan_set(args: argparse.Namespace) -> None:
    set_fan_pwm(args.pwm, args.value, args.dry_run)


def cmd_screens(args: argparse.Namespace) -> None:
    targets = list_screen_targets()
    if not targets:
        print("Nenhuma tela detectada. Em Wayland, execute dentro da sessão gráfica.")
        return
    for target in targets:
        resolution = "resolução desconhecida" if not target.get("width") else f"{target['width']}x{target['height']}"
        extra = f" | {target.get('name')}" if target.get("name") else ""
        print(f"{target['kind']}: {target['id']} | {resolution}{extra}")


def cmd_screen_capture(args: argparse.Namespace) -> None:
    output_dir = Path(args.output_dir).expanduser()
    try:
        captures = capture_all_screens(output_dir)
    except RuntimeError as exc:
        print(f"Falha na captura: {exc}", file=sys.stderr)
        raise SystemExit(1)
    for capture in captures:
        print(capture)


def cmd_screen_theme(args: argparse.Namespace) -> None:
    try:
        theme = create_screen_theme(args.name, args.title, args.background, args.accent, args.width, args.height, Path(args.output_dir).expanduser())
    except ValueError as exc:
        print(f"Tema inválido: {exc}", file=sys.stderr)
        raise SystemExit(2)
    print(theme)


def cmd_sensors(args: argparse.Namespace) -> None:
    readings = read_sensors()
    if not readings:
        print("Nenhum sensor encontrado ou o comando 'sensors' não está disponível.")
        return
    for name, value in readings:
        if value is not None:
            unit = "°C" if "temp" in name.lower() else ""
            print(f"{name}: {value}{unit}")


def cmd_profile(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    profile_name = normalize_profile_name(args.profile)
    profiles = config.get("profiles", {})
    profile = profiles.get(profile_name)
    if profile is None:
        print(f"Perfil '{args.profile}' não encontrado.")
        return
    profile = dict(profile)
    profile["name"] = profile_name
    apply_profile(profile, config, args.dry_run)


def cmd_monitor(args: argparse.Namespace) -> None:
    config = load_config(args.config)
    if args.once:
        readings = read_sensors()
        temperature = pick_temperature(readings)
        profile = select_profile(temperature, config, args.profile)
        if profile is None:
            print("Nenhuma leitura de temperatura disponível.")
            return
        print(f"Temperatura detectada: {temperature}°C")
        profile = dict(profile)
        profile["name"] = normalize_profile_name(args.profile or "") or ""
        apply_profile(profile, config, args.dry_run)
        return

    print("Monitoramento contínuo iniciado. Pressione Ctrl+C para parar.")
    while True:
        readings = read_sensors()
        temperature = pick_temperature(readings)
        profile = select_profile(temperature, config, args.profile)
        print(f"Temperatura detectada: {temperature}°C")
        if profile:
            profile = dict(profile)
            profile["name"] = normalize_profile_name(args.profile or "") or ""
            apply_profile(profile, config, args.dry_run)
        time.sleep(args.interval)


def cmd_install_service(args: argparse.Namespace) -> None:
    service_dir = Path.home() / ".config/systemd/user"
    service_dir.mkdir(parents=True, exist_ok=True)
    service_path = service_dir / "hyte-control.service"
    content = f"""[Unit]
Description=HYTE Control monitor
After=network.target

[Service]
ExecStart={sys.executable} {ROOT / 'app.py'} monitor --interval 5
WorkingDirectory={ROOT}
Restart=always

[Install]
WantedBy=default.target
"""
    service_path.write_text(content, encoding="utf-8")
    print(f"Serviço instalado em {service_path}")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "hyte-control.service"], check=False)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _with_q60(action) -> None:
    try:
        with nexus.Q60Serial() as controller:
            action(controller)
    except nexus.NexusLinuxError as exc:
        print(f"Q60: {exc}", file=sys.stderr)
        raise SystemExit(1)


def cmd_q60_status(args: argparse.Namespace) -> None:
    diagnostics = nexus.q60_diagnostics()
    try:
        status = nexus.q60_status()
    except nexus.NexusLinuxError as exc:
        status = {"available": False, "error": str(exc)}
    else:
        status["available"] = True
    data = {"diagnostics": diagnostics, "status": status}
    if args.json:
        _print_json(data)
        return
    print("THICC Q60")
    print(f"  Serial: {diagnostics.get('serial_port') or 'não encontrado'}")
    print(f"  Tela ADB: {'conectada' if diagnostics.get('display_connected') else 'não conectada'}")
    if not status["available"]:
        print(f"  Controle direto: indisponível — {status['error']}")
        return
    print(f"  Firmware: {status['firmware']['text']}")
    print(f"  Líquido: entrada {status['liquid_in_c']}°C | saída {status['liquid_out_c']}°C")
    print(f"  Bomba: {status['pump_rpm'] or '?'} RPM | modo: {status['mode']}")
    print(f"  Fans: {status['fan_direction']} | aviso: {status['warning']}")
    for port, devices in status["channels"].items():
        print(f"  {port}: {len(devices)} dispositivo(s)")
        for device in devices:
            rpm = device.get("fan_rpm")
            if isinstance(rpm, list):
                rpm = ", ".join(str(value) for value in rpm if value is not None)
            print(f"    - {device['type']} #{device['index']}: {rpm or '-'} RPM")


def cmd_q60_mode(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        controller.set_cooling_mode(args.mode)
        print(f"Modo de refrigeração Q60 definido como {args.mode}.")
    _with_q60(action)
    if args.mode == "software":
        print("Atenção: o modo software exige `python3 app.py q60 daemon` em execução para não expirar após 5 segundos.")


def cmd_q60_pump(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        controller.set_pump_percent(args.percent)
        print(f"Bomba Q60 definida em {args.percent}%.")
    _with_q60(action)
    print("Execute `q60 daemon` para manter o controle por software ativo.")


def cmd_q60_fans(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        count = controller.set_fans_percent(args.percent, args.channel, args.devices)
        print(f"{count} dispositivo(s) no canal {args.channel} definido(s) em {args.percent}%.")
    _with_q60(action)
    print("Execute `q60 daemon` para manter o controle por software ativo.")


def cmd_q60_rgb(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        if args.channel:
            leds = args.leds
            if leds is None:
                leds = 42 if args.channel == 3 else 4 if args.channel == 4 else 1
            controller.set_rgb(args.channel, leds, args.color)
            print(f"RGB do canal {args.channel} aplicado em {leds} LED(s).")
        else:
            counts = controller.set_all_rgb(args.color, include_ports=not args.local_only)
            print("RGB aplicado: " + ", ".join(f"{name}={count}" for name, count in counts.items()))
    _with_q60(action)
    print("Execute `q60 daemon` para manter a iluminação por software ativa.")


def cmd_q60_curve(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        controller.set_default_curve(args.mode, args.pumps, args.fans, args.temperatures)
        print("Curva persistente gravada no firmware do Q60.")
    _with_q60(action)


def cmd_q60_default_curve(args: argparse.Namespace) -> None:
    def action(controller) -> None:
        data = controller.default_curve()
        _print_json(data) if args.json else print(
            f"Modo: {data['mode']} | bomba: {data['pumps']} | fans: {data['fans']} | temperaturas: {data['temperatures']}"
        )
    _with_q60(action)


def cmd_q60_daemon(args: argparse.Namespace) -> None:
    keepalive = nexus.Q60Keepalive(interval=args.interval)
    keepalive.start()
    print("Keepalive Q60 iniciado. Pressione Ctrl+C para restaurar o controle padrão do firmware.")
    try:
        while True:
            if keepalive.last_error:
                print(f"Q60: {keepalive.last_error}")
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nKeepalive Q60 encerrado.")
    finally:
        keepalive.stop()


def cmd_q60_permissions(args: argparse.Namespace) -> None:
    rule = ROOT / "udev" / "99-hyte-thicc-q60.rules"
    if not rule.exists():
        print(f"Regra udev ausente: {rule}", file=sys.stderr)
        raise SystemExit(1)
    print("Para habilitar o controle direto do Q60, execute uma vez:")
    print(f"  sudo install -m 644 {rule} /etc/udev/rules.d/99-hyte-thicc-q60.rules")
    print("  sudo udevadm control --reload-rules && sudo udevadm trigger")
    print("Depois desconecte/reconecte o USB interno ou reinicie a sessão.")


def cmd_display_status(args: argparse.Namespace) -> None:
    data = {"config": nexus.load_display_config(), "q60": nexus.q60_diagnostics(), "media": []}
    if nexus.MEDIA_DIR.exists():
        data["media"] = [path.name for path in sorted(nexus.MEDIA_DIR.iterdir()) if path.is_file()]
    _print_json(data) if args.json else print(
        f"Modo: {data['config']['mode']} | mídia: {', '.join(data['media']) or 'nenhuma'} | "
        f"tela ADB: {'conectada' if data['q60']['display_connected'] else 'não conectada'}"
    )


def cmd_display_start(args: argparse.Namespace) -> None:
    server = nexus.NexusDashboardServer(args.port)
    try:
        port = server.start()
        if not args.no_launch:
            url = nexus.launch_q60_dashboard(port, serial=args.serial, immersive=not args.no_immersive)
            print(f"Dashboard aberto no Q60: {url}")
        else:
            print(f"Dashboard disponível em http://127.0.0.1:{port}/")
        print("Servidor de tela ativo. Pressione Ctrl+C para encerrar.")
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, nexus.NexusLinuxError) as exc:
        if not isinstance(exc, KeyboardInterrupt):
            print(f"Tela Q60: {exc}", file=sys.stderr)
            raise SystemExit(1)
    finally:
        server.stop()


def cmd_display_launch(args: argparse.Namespace) -> None:
    try:
        url = nexus.launch_q60_dashboard(args.port, serial=args.serial, immersive=not args.no_immersive)
    except nexus.NexusLinuxError as exc:
        print(f"Tela Q60: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Dashboard aberto no Q60: {url}")


def cmd_display_media(args: argparse.Namespace) -> None:
    try:
        filename = nexus.add_media(args.file, transcode=args.transcode)
        config = nexus.display_media_mode(filename, args.mode)
    except (OSError, ValueError, nexus.NexusLinuxError) as exc:
        print(f"Mídia: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Mídia selecionada: {filename} ({config['mode']}).")


def cmd_display_gallery(args: argparse.Namespace) -> None:
    try:
        names = [nexus.add_media(path, transcode=args.transcode) for path in args.files]
        config = nexus.display_gallery_mode(names, args.interval)
    except (OSError, ValueError, nexus.NexusLinuxError) as exc:
        print(f"Galeria: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Galeria configurada com {len(config['media'])} arquivo(s).")


def cmd_display_sensors(args: argparse.Namespace) -> None:
    try:
        config = nexus.update_display_config(mode="sensors", title=args.title, background=args.background, accent=args.accent)
    except ValueError as exc:
        print(f"Tela: {exc}", file=sys.stderr)
        raise SystemExit(2)
    print(f"Painel de sensores configurado: {config['title']}.")


def cmd_display_restore(args: argparse.Namespace) -> None:
    try:
        nexus.restore_q60_native_screen(args.serial)
    except nexus.NexusLinuxError as exc:
        print(f"Tela Q60: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print("Aplicativo nativo da tela Q60 restaurado.")


def cmd_display_capture(args: argparse.Namespace) -> None:
    destination = Path(args.output).expanduser()
    try:
        nexus.q60_screenshot(destination, args.serial)
    except nexus.NexusLinuxError as exc:
        print(f"Tela Q60: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(destination)


def build_parser() -> argparse.ArgumentParser:
    common = build_common_parser()
    parser = argparse.ArgumentParser(description="Controle HYTE THICC Q60 e monitoramento de sensores", parents=[common])
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="Lista dispositivos compatíveis", parents=[common])
    list_parser.set_defaults(func=cmd_list)

    scan_parser = subparsers.add_parser("scan", help="Detecta RGB, fans e limitações de telas/LCD", parents=[common])
    scan_parser.set_defaults(func=cmd_scan)

    rgb_all_parser = subparsers.add_parser("rgb-all", help="Aplica uma cor em todos os dispositivos RGB detectados", parents=[common])
    rgb_all_parser.add_argument("--color", required=True)
    rgb_all_parser.add_argument("--brightness", type=int, default=None)
    rgb_all_parser.add_argument("--mode", default=None, help="Modo desejado, se o dispositivo suportar")
    rgb_all_parser.set_defaults(func=cmd_rgb_all)

    set_parser = subparsers.add_parser("set", help="Define uma cor estática", parents=[common])
    set_parser.add_argument("--device", default="HYTE THICC Q60")
    set_parser.add_argument("--color", required=True)
    set_parser.add_argument("--brightness", type=int, default=None)
    set_parser.set_defaults(func=cmd_set)

    effect_parser = subparsers.add_parser("effect", help="Aplica um efeito", parents=[common])
    effect_parser.add_argument("--device", default="HYTE THICC Q60")
    effect_parser.add_argument("--zone", type=int, default=None)
    effect_parser.add_argument("--color")
    effect_parser.add_argument("--brightness", type=int, default=None)
    effect_parser.add_argument("--speed", type=int, default=None)
    effect_parser.add_argument("mode", choices=["breathing", "rainbow", "static", "wave", "spectrum"], default="static")
    effect_parser.set_defaults(func=cmd_effect)

    sensors_parser = subparsers.add_parser("sensors", help="Mostra sensores disponíveis do sistema", parents=[common])
    sensors_parser.set_defaults(func=cmd_sensors)

    fans_parser = subparsers.add_parser("fans", help="Lista fans e canais PWM expostos pelo Linux", parents=[common])
    fans_parser.set_defaults(func=cmd_fans)

    fan_set_parser = subparsers.add_parser("fan-set", help="Define valor PWM de uma fan exposta pelo Linux", parents=[common])
    fan_set_parser.add_argument("--pwm", required=True, help="Caminho PWM, exemplo: /sys/class/hwmon/hwmon3/pwm2")
    fan_set_parser.add_argument("--value", required=True, type=int, help="Valor PWM de 0 a 255")
    fan_set_parser.set_defaults(func=cmd_fan_set)

    screens_parser = subparsers.add_parser("screens", help="Lista todas as telas do desktop e LCDs USB detectáveis", parents=[common])
    screens_parser.set_defaults(func=cmd_screens)

    capture_parser = subparsers.add_parser("screen-capture", help="Captura todas as telas do desktop em PNG", parents=[common])
    capture_parser.add_argument("--output-dir", default=str(SCREEN_OUTPUT_DIR), help="Pasta de saída das capturas")
    capture_parser.set_defaults(func=cmd_screen_capture)

    theme_parser = subparsers.add_parser("screen-theme", help="Cria um painel SVG personalizado para tela/LCD", parents=[common])
    theme_parser.add_argument("--name", default="hyte-panel", help="Nome do arquivo do tema")
    theme_parser.add_argument("--title", default="HYTE CONTROL", help="Título mostrado no painel")
    theme_parser.add_argument("--background", default="10131A", help="Cor de fundo em hexadecimal")
    theme_parser.add_argument("--accent", default="00AAFF", help="Cor de destaque em hexadecimal")
    theme_parser.add_argument("--width", type=int, default=480)
    theme_parser.add_argument("--height", type=int, default=480)
    theme_parser.add_argument("--output-dir", default=str(SCREEN_OUTPUT_DIR), help="Pasta onde salvar o tema")
    theme_parser.set_defaults(func=cmd_screen_theme)

    profile_parser = subparsers.add_parser("profile", help="Aplica um perfil explícito: jogo, filme ou silencio", parents=[common])
    profile_parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    profile_parser.add_argument("profile", choices=["jogo", "filme", "silencio"], help="Perfil a aplicar")
    profile_parser.set_defaults(func=cmd_profile)

    monitor_parser = subparsers.add_parser("monitor", help="Monitora temperatura e aplica um perfil RGB", parents=[common])
    monitor_parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    monitor_parser.add_argument("--interval", type=int, default=5)
    monitor_parser.add_argument("--once", action="store_true", help="Executa uma única leitura e sai")
    monitor_parser.add_argument("--profile", default=None, help="Força um perfil específico: jogo, filme ou silencio")
    monitor_parser.set_defaults(func=cmd_monitor)

    install_parser = subparsers.add_parser("install-service", help="Instala o serviço systemd em background", parents=[common])
    install_parser.set_defaults(func=cmd_install_service)

    q60_parser = subparsers.add_parser("q60", help="Controle nativo do THICC Q60 pelo protocolo oficial", parents=[common])
    q60_subparsers = q60_parser.add_subparsers(dest="q60_command", required=True)

    q60_status_parser = q60_subparsers.add_parser("status", help="Lê bomba, fans, canais e diagnóstico da tela")
    q60_status_parser.add_argument("--json", action="store_true")
    q60_status_parser.set_defaults(func=cmd_q60_status)

    q60_mode_parser = q60_subparsers.add_parser("mode", help="Alterna o modo de refrigeração")
    q60_mode_parser.add_argument("mode", choices=["software", "motherboard", "temperatura"])
    q60_mode_parser.set_defaults(func=cmd_q60_mode)

    q60_pump_parser = q60_subparsers.add_parser("pump", help="Define a velocidade da bomba no modo software")
    q60_pump_parser.add_argument("--percent", type=int, required=True)
    q60_pump_parser.set_defaults(func=cmd_q60_pump)

    q60_fans_parser = q60_subparsers.add_parser("fans", help="Define a velocidade das fans Nexus no modo software")
    q60_fans_parser.add_argument("--percent", type=int, required=True)
    q60_fans_parser.add_argument("--channel", type=int, choices=[1, 2], default=2, help="1=Type-C, 2=Type-M")
    q60_fans_parser.add_argument("--devices", type=int, default=None, help="Quantidade de dispositivos no canal; detectada automaticamente por padrão")
    q60_fans_parser.set_defaults(func=cmd_q60_fans)

    q60_rgb_parser = q60_subparsers.add_parser("rgb", help="Controla os LEDs do Q60, fans e Nexus Link")
    q60_rgb_parser.add_argument("--color", required=True, help="Cor hexadecimal, por exemplo 00AAFF")
    q60_rgb_parser.add_argument("--channel", type=int, choices=[1, 2, 3, 4], default=None, help="1=Type-C, 2=Type-M, 3=anel LCD, 4=logo")
    q60_rgb_parser.add_argument("--leds", type=int, default=None, help="Quantidade de LEDs quando um canal específico é usado")
    q60_rgb_parser.add_argument("--local-only", action="store_true", help="Aplica apenas no anel LCD e logo")
    q60_rgb_parser.set_defaults(func=cmd_q60_rgb)

    q60_curve_parser = q60_subparsers.add_parser("curve", help="Grava uma curva persistente no firmware (modo fallback)")
    q60_curve_parser.add_argument("--mode", choices=["motherboard", "temperatura"], default="temperatura")
    q60_curve_parser.add_argument("--pumps", type=int, nargs=3, metavar=("P1", "P2", "P3"), default=[45, 70, 100])
    q60_curve_parser.add_argument("--fans", type=int, nargs=3, metavar=("F1", "F2", "F3"), default=[35, 65, 100])
    q60_curve_parser.add_argument("--temperatures", type=int, nargs=3, metavar=("T1", "T2", "T3"), default=[35, 50, 65])
    q60_curve_parser.set_defaults(func=cmd_q60_curve)

    q60_default_parser = q60_subparsers.add_parser("default-curve", help="Lê a curva persistente do firmware")
    q60_default_parser.add_argument("--json", action="store_true")
    q60_default_parser.set_defaults(func=cmd_q60_default_curve)

    q60_daemon_parser = q60_subparsers.add_parser("daemon", help="Mantém controle RGB/fans por software ativo")
    q60_daemon_parser.add_argument("--interval", type=float, default=2.0)
    q60_daemon_parser.set_defaults(func=cmd_q60_daemon)

    q60_permissions_parser = q60_subparsers.add_parser("permissions", help="Mostra como habilitar acesso ao controlador serial")
    q60_permissions_parser.set_defaults(func=cmd_q60_permissions)

    display_parser = subparsers.add_parser("display", help="Mídia, sensores e dashboard na tela Android do Q60", parents=[common])
    display_subparsers = display_parser.add_subparsers(dest="display_command", required=True)

    display_status_parser = display_subparsers.add_parser("status", help="Mostra configuração da tela e biblioteca de mídia")
    display_status_parser.add_argument("--json", action="store_true")
    display_status_parser.set_defaults(func=cmd_display_status)

    display_start_parser = display_subparsers.add_parser("start", help="Inicia o dashboard e abre-o na tela Q60")
    display_start_parser.add_argument("--port", type=int, default=8765)
    display_start_parser.add_argument("--serial", default=None)
    display_start_parser.add_argument("--no-launch", action="store_true")
    display_start_parser.add_argument("--no-immersive", action="store_true")
    display_start_parser.set_defaults(func=cmd_display_start)

    display_launch_parser = display_subparsers.add_parser("launch", help="Abre um dashboard já em execução na tela Q60")
    display_launch_parser.add_argument("--port", type=int, default=8765)
    display_launch_parser.add_argument("--serial", default=None)
    display_launch_parser.add_argument("--no-immersive", action="store_true")
    display_launch_parser.set_defaults(func=cmd_display_launch)

    display_media_parser = display_subparsers.add_parser("media", help="Adiciona uma imagem/GIF/vídeo e o seleciona para a tela")
    display_media_parser.add_argument("file")
    display_media_parser.add_argument("--mode", choices=["image", "video"], default=None)
    display_media_parser.add_argument("--transcode", action="store_true", help="Converte formatos não suportados para MP4")
    display_media_parser.set_defaults(func=cmd_display_media)

    display_gallery_parser = display_subparsers.add_parser("gallery", help="Adiciona arquivos e cria uma galeria na tela")
    display_gallery_parser.add_argument("files", nargs="+")
    display_gallery_parser.add_argument("--interval", type=int, default=8)
    display_gallery_parser.add_argument("--transcode", action="store_true")
    display_gallery_parser.set_defaults(func=cmd_display_gallery)

    display_sensors_parser = display_subparsers.add_parser("sensors", help="Configura o painel de sensores em tempo real")
    display_sensors_parser.add_argument("--title", default="HYTE CONTROL")
    display_sensors_parser.add_argument("--background", default="10131A")
    display_sensors_parser.add_argument("--accent", default="00AAFF")
    display_sensors_parser.set_defaults(func=cmd_display_sensors)

    display_restore_parser = display_subparsers.add_parser("restore", help="Restaura o aplicativo nativo do Q60")
    display_restore_parser.add_argument("--serial", default=None)
    display_restore_parser.set_defaults(func=cmd_display_restore)

    display_capture_parser = display_subparsers.add_parser("capture", help="Captura o que está sendo mostrado no Q60")
    display_capture_parser.add_argument("--output", default=str(SCREEN_OUTPUT_DIR / "q60-display.png"))
    display_capture_parser.add_argument("--serial", default=None)
    display_capture_parser.set_defaults(func=cmd_display_capture)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
