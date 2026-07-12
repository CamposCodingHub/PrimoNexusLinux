#!/usr/bin/env python3
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

import app as backend

ROOT = Path(__file__).resolve().parent


@dataclass
class OperationResult:
    ok: bool
    message: str


class ControlBackend:
    def __init__(self):
        self._display_server = None
        self._q60_keepalive = None

    def scan(self) -> Dict[str, Any]:
        return {
            "devices": backend.get_openrgb_devices(),
            "fans": backend.list_hwmon_fans(),
            "sensors": backend.read_sensors(),
        }

    def apply_rgb(self, device: str, color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
        try:
            backend.run_openrgb(backend.build_openrgb_args(device, color=color, brightness=brightness, mode=mode))
        except SystemExit as exc:
            return OperationResult(False, f"OpenRGB falhou com codigo {exc.code}.")
        return OperationResult(True, f"RGB aplicado em {device}.")

    def apply_rgb_all(self, devices: List[Dict[str, Any]], color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
        applied = 0
        for device in devices:
            chosen_mode = backend.choose_mode(device, mode)
            try:
                backend.run_openrgb(backend.build_openrgb_args(device["name"], color=color, brightness=brightness, mode=chosen_mode))
            except SystemExit as exc:
                return OperationResult(False, f"Falha em {device['name']}: codigo {exc.code}.")
            applied += 1
        return OperationResult(True, f"RGB aplicado em {applied} dispositivo(s).")

    def set_fan_pwm(self, pwm_path: str, value: int) -> OperationResult:
        try:
            backend.set_fan_pwm(pwm_path, value)
        except OSError as exc:
            return OperationResult(False, f"Nao foi possivel gravar no PWM: {exc}")
        except ValueError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"PWM ajustado para {value}.")

    def screens(self) -> List[Dict[str, Any]]:
        return backend.list_screen_targets()

    def capture_screens(self) -> OperationResult:
        try:
            captures = backend.capture_all_screens()
        except RuntimeError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, "Captura salva em " + ", ".join(str(path) for path in captures))

    def create_screen_theme(self, title: str, background: str, accent: str) -> OperationResult:
        try:
            path = backend.create_screen_theme("hyte-panel", title, background, accent, 480, 480)
        except ValueError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"Painel personalizado salvo em {path}.")

    def q60_status(self) -> Dict[str, Any]:
        return backend.nexus.q60_status()

    def q60_set_pump(self, percent: int) -> OperationResult:
        try:
            with backend.nexus.Q60Serial() as q60:
                q60.set_pump_percent(percent)
            self._start_q60_keepalive()
        except (ValueError, backend.nexus.NexusLinuxError) as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"Bomba Q60 definida em {percent}%.")

    def q60_set_fans(self, percent: int) -> OperationResult:
        try:
            with backend.nexus.Q60Serial() as q60:
                count = q60.set_fans_percent(percent, channel=2)
            self._start_q60_keepalive()
        except (ValueError, backend.nexus.NexusLinuxError) as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"{count} dispositivo(s) de fan definido(s) em {percent}%.")

    def q60_set_rgb(self, color: str) -> OperationResult:
        try:
            with backend.nexus.Q60Serial() as q60:
                q60.set_all_rgb(color)
            self._start_q60_keepalive()
        except (ValueError, backend.nexus.NexusLinuxError) as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, "RGB do Q60 aplicado.")

    def _start_q60_keepalive(self) -> None:
        if self._q60_keepalive is None:
            self._q60_keepalive = backend.nexus.Q60Keepalive()
        self._q60_keepalive.start()

    def display_sensors(self, title: str, background: str, accent: str) -> OperationResult:
        try:
            backend.nexus.update_display_config(mode="sensors", title=title, background=background, accent=accent)
        except ValueError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, "Painel de sensores configurado para a tela Q60.")

    def display_media(self, path: str) -> OperationResult:
        try:
            filename = backend.nexus.add_media(path)
            config = backend.nexus.display_media_mode(filename)
        except (OSError, ValueError, backend.nexus.NexusLinuxError) as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"{filename} selecionado no modo {config['mode']}.")

    def start_q60_display(self) -> OperationResult:
        try:
            if self._display_server is None:
                self._display_server = backend.nexus.NexusDashboardServer()
                self._display_server.start()
            url = backend.nexus.launch_q60_dashboard(self._display_server.port)
        except backend.nexus.NexusLinuxError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, f"Dashboard aberto no Q60: {url}")

    def restore_q60_display(self) -> OperationResult:
        try:
            backend.nexus.restore_q60_native_screen()
        except backend.nexus.NexusLinuxError as exc:
            return OperationResult(False, str(exc))
        return OperationResult(True, "Aplicativo original do Q60 restaurado.")


class AppController:
    def __init__(self, service: Optional[ControlBackend] = None):
        self.service = service or ControlBackend()
        self.devices: List[Dict[str, Any]] = []
        self.fans: List[Dict[str, str]] = []
        self.sensors: List[tuple[str, Optional[float]]] = []
        self.screens: List[Dict[str, Any]] = []
        self.q60: Dict[str, Any] = {}

    def refresh(self) -> OperationResult:
        try:
            data = self.service.scan()
        except Exception as exc:
            return OperationResult(False, f"Falha na deteccao: {exc}")
        self.devices = data.get("devices", [])
        self.fans = data.get("fans", [])
        self.sensors = data.get("sensors", [])
        try:
            self.screens = self.service.screens()
        except Exception:
            self.screens = []
        try:
            self.q60 = self.service.q60_status()
        except Exception as exc:
            self.q60 = {"available": False, "error": str(exc)}
        return OperationResult(True, "Deteccao atualizada.")

    def selected_device(self, index: Optional[int]) -> Optional[Dict[str, Any]]:
        if index is None or index < 0 or index >= len(self.devices):
            return None
        return self.devices[index]

    def selected_fan(self, index: Optional[int]) -> Optional[Dict[str, str]]:
        if index is None or index < 0 or index >= len(self.fans):
            return None
        return self.fans[index]

    def apply_rgb(self, index: Optional[int], color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
        device = self.selected_device(index)
        if not device:
            return OperationResult(False, "Selecione um dispositivo RGB.")
        chosen_mode = backend.choose_mode(device, mode)
        if mode and chosen_mode is None:
            chosen_mode = None
        return self.service.apply_rgb(device["name"], color, brightness, chosen_mode)

    def apply_rgb_all(self, color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
        if not self.devices:
            return OperationResult(False, "Nenhum dispositivo RGB detectado.")
        return self.service.apply_rgb_all(self.devices, color, brightness, mode)

    def set_fan_pwm(self, index: Optional[int], value: int) -> OperationResult:
        fan = self.selected_fan(index)
        if not fan:
            return OperationResult(False, "Selecione uma fan.")
        pwm_path = fan.get("pwm", "")
        if not pwm_path:
            return OperationResult(False, "Esta fan nao expoe canal PWM.")
        return self.service.set_fan_pwm(pwm_path, value)

    def capture_screens(self) -> OperationResult:
        return self.service.capture_screens()

    def create_screen_theme(self, title: str, background: str, accent: str) -> OperationResult:
        return self.service.create_screen_theme(title, background, accent)

    def q60_set_pump(self, percent: int) -> OperationResult:
        return self.service.q60_set_pump(percent)

    def q60_set_fans(self, percent: int) -> OperationResult:
        return self.service.q60_set_fans(percent)

    def q60_set_rgb(self, color: str) -> OperationResult:
        return self.service.q60_set_rgb(color)

    def display_sensors(self, title: str, background: str, accent: str) -> OperationResult:
        return self.service.display_sensors(title, background, accent)

    def display_media(self, path: str) -> OperationResult:
        return self.service.display_media(path)

    def start_q60_display(self) -> OperationResult:
        return self.service.start_q60_display()

    def restore_q60_display(self) -> OperationResult:
        return self.service.restore_q60_display()


def create_app(service: Optional[ControlBackend] = None):
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    class HyteControlApp(Gtk.Window):
        def __init__(self):
            super().__init__(title="HYTE Control")
            self.set_default_size(980, 640)
            self.set_size_request(880, 560)
            self.controller = AppController(service)
            self.status_label = Gtk.Label(label="Pronto.", xalign=0)
            self.color_entry = Gtk.Entry()
            self.color_entry.set_text("00AAFF")
            self.mode_combo = Gtk.ComboBoxText()
            for mode in ["static", "breathing", "rainbow", "wave", "spectrum"]:
                self.mode_combo.append_text(mode)
            self.mode_combo.set_active(0)
            self.brightness_spin = Gtk.SpinButton()
            self.brightness_spin.set_range(0, 100)
            self.brightness_spin.set_value(60)
            self.fan_pwm_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 255, 1)
            self.fan_pwm_scale.set_value(128)
            self.screen_title_entry = Gtk.Entry()
            self.screen_title_entry.set_text("HYTE CONTROL")
            self.screen_background_entry = Gtk.Entry()
            self.screen_background_entry.set_text("10131A")
            self.screen_accent_entry = Gtk.Entry()
            self.screen_accent_entry.set_text("00AAFF")
            self.q60_pump_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.q60_pump_scale.set_value(70)
            self.q60_fans_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.q60_fans_scale.set_value(70)
            self.selected_device_index: Optional[int] = None
            self.selected_fan_index: Optional[int] = None
            self._build()
            self.refresh_data()

        def _build(self) -> None:
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            outer.set_border_width(10)
            self.add(outer)

            notebook = Gtk.Notebook()
            outer.pack_start(notebook, True, True, 0)

            overview = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            rgb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            fans = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            cooling = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            lcd = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            notebook.append_page(overview, Gtk.Label(label="Visao geral"))
            notebook.append_page(rgb, Gtk.Label(label="RGB"))
            notebook.append_page(fans, Gtk.Label(label="Fans"))
            notebook.append_page(cooling, Gtk.Label(label="Q60 / Resfriamento"))
            notebook.append_page(lcd, Gtk.Label(label="Tela Q60"))

            self._build_overview(overview)
            self._build_rgb(rgb)
            self._build_fans(fans)
            self._build_cooling(cooling)
            self._build_lcd(lcd)
            outer.pack_start(self.status_label, False, False, 0)

        def _build_overview(self, parent) -> None:
            button = Gtk.Button(label="Atualizar")
            button.connect("clicked", lambda _button: self.refresh_data())
            parent.pack_start(button, False, False, 0)

            self.overview_buffer = Gtk.TextBuffer()
            view = Gtk.TextView(buffer=self.overview_buffer)
            view.set_editable(False)
            view.set_wrap_mode(Gtk.WrapMode.WORD)
            scroll = Gtk.ScrolledWindow()
            scroll.add(view)
            parent.pack_start(scroll, True, True, 0)

        def _build_rgb(self, parent) -> None:
            self.rgb_store = Gtk.ListStore(str, str, str)
            self.rgb_view = Gtk.TreeView(model=self.rgb_store)
            for index, title in enumerate(["Dispositivo", "Modos", "Zonas"]):
                renderer = Gtk.CellRendererText()
                column = Gtk.TreeViewColumn(title, renderer, text=index)
                column.set_resizable(True)
                self.rgb_view.append_column(column)
            self.rgb_view.get_selection().connect("changed", self._on_rgb_select)
            scroll = Gtk.ScrolledWindow()
            scroll.add(self.rgb_view)
            parent.pack_start(scroll, True, True, 0)

            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            parent.pack_start(controls, False, False, 0)
            controls.pack_start(Gtk.Label(label="Cor"), False, False, 0)
            controls.pack_start(self.color_entry, False, False, 0)
            controls.pack_start(Gtk.Label(label="Modo"), False, False, 0)
            controls.pack_start(self.mode_combo, False, False, 0)
            controls.pack_start(Gtk.Label(label="Brilho"), False, False, 0)
            controls.pack_start(self.brightness_spin, False, False, 0)
            selected = Gtk.Button(label="Aplicar selecionado")
            selected.connect("clicked", lambda _button: self.apply_selected_rgb())
            controls.pack_start(selected, False, False, 0)
            all_button = Gtk.Button(label="Aplicar em todos")
            all_button.connect("clicked", lambda _button: self.apply_all_rgb())
            controls.pack_start(all_button, False, False, 0)

        def _build_fans(self, parent) -> None:
            self.fan_store = Gtk.ListStore(str, str, str)
            self.fan_view = Gtk.TreeView(model=self.fan_store)
            for index, title in enumerate(["Fan", "RPM", "PWM"]):
                renderer = Gtk.CellRendererText()
                column = Gtk.TreeViewColumn(title, renderer, text=index)
                column.set_resizable(True)
                self.fan_view.append_column(column)
            self.fan_view.get_selection().connect("changed", self._on_fan_select)
            scroll = Gtk.ScrolledWindow()
            scroll.add(self.fan_view)
            parent.pack_start(scroll, True, True, 0)

            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            parent.pack_start(controls, False, False, 0)
            controls.pack_start(Gtk.Label(label="PWM"), False, False, 0)
            controls.pack_start(self.fan_pwm_scale, True, True, 0)
            apply = Gtk.Button(label="Aplicar PWM")
            apply.connect("clicked", lambda _button: self.apply_fan_pwm())
            controls.pack_start(apply, False, False, 0)

        def _build_cooling(self, parent) -> None:
            hint = Gtk.Label(
                label="Controle nativo do THICC Q60. O modo software permanece ativo enquanto esta janela estiver aberta.",
                xalign=0,
            )
            hint.set_line_wrap(True)
            parent.pack_start(hint, False, False, 0)

            self.q60_buffer = Gtk.TextBuffer()
            view = Gtk.TextView(buffer=self.q60_buffer)
            view.set_editable(False)
            view.set_wrap_mode(Gtk.WrapMode.WORD)
            scroll = Gtk.ScrolledWindow()
            scroll.set_min_content_height(180)
            scroll.add(view)
            parent.pack_start(scroll, True, True, 0)

            pump = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            pump.pack_start(Gtk.Label(label="Bomba", xalign=0), False, False, 0)
            pump.pack_start(self.q60_pump_scale, True, True, 0)
            pump_button = Gtk.Button(label="Aplicar bomba")
            pump_button.connect("clicked", lambda _button: self.apply_q60_pump())
            pump.pack_start(pump_button, False, False, 0)
            parent.pack_start(pump, False, False, 0)

            fan = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            fan.pack_start(Gtk.Label(label="Fans Q60", xalign=0), False, False, 0)
            fan.pack_start(self.q60_fans_scale, True, True, 0)
            fan_button = Gtk.Button(label="Aplicar fans")
            fan_button.connect("clicked", lambda _button: self.apply_q60_fans())
            fan.pack_start(fan_button, False, False, 0)
            parent.pack_start(fan, False, False, 0)

            rgb = Gtk.Button(label="Aplicar cor atual no RGB Q60")
            rgb.connect("clicked", lambda _button: self.apply_q60_rgb())
            parent.pack_start(rgb, False, False, 0)

        def _build_lcd(self, parent) -> None:
            msg = "A tela Android do THICC Q60 recebe o dashboard local por ADB: sensores em tempo real, imagens, GIFs e vídeos. O servidor deve permanecer aberto enquanto a mídia estiver em uso."
            label = Gtk.Label(label=msg, xalign=0)
            label.set_line_wrap(True)
            parent.pack_start(label, False, False, 0)

            self.screen_buffer = Gtk.TextBuffer()
            view = Gtk.TextView(buffer=self.screen_buffer)
            view.set_editable(False)
            scroll = Gtk.ScrolledWindow()
            scroll.set_min_content_height(160)
            scroll.add(view)
            parent.pack_start(scroll, True, True, 0)

            grid = Gtk.Grid(column_spacing=8, row_spacing=8)
            for row, (label_text, widget) in enumerate([
                ("Título", self.screen_title_entry), ("Fundo", self.screen_background_entry), ("Destaque", self.screen_accent_entry),
            ]):
                grid.attach(Gtk.Label(label=label_text, xalign=0), 0, row, 1, 1)
                grid.attach(widget, 1, row, 1, 1)
            parent.pack_start(grid, False, False, 0)

            controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            capture = Gtk.Button(label="Capturar todas as telas")
            capture.connect("clicked", lambda _button: self.capture_screens())
            controls.pack_start(capture, False, False, 0)
            theme = Gtk.Button(label="Criar painel personalizado")
            theme.connect("clicked", lambda _button: self.create_screen_theme())
            controls.pack_start(theme, False, False, 0)
            parent.pack_start(controls, False, False, 0)

            media_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.media_chooser = Gtk.FileChooserButton(title="Escolha uma imagem, GIF ou vídeo", action=Gtk.FileChooserAction.OPEN)
            media_box.pack_start(self.media_chooser, True, True, 0)
            media_button = Gtk.Button(label="Usar mídia no Q60")
            media_button.connect("clicked", lambda _button: self.select_q60_media())
            media_box.pack_start(media_button, False, False, 0)
            parent.pack_start(media_box, False, False, 0)

            q60_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            sensors = Gtk.Button(label="Painel de sensores")
            sensors.connect("clicked", lambda _button: self.configure_q60_sensors())
            q60_controls.pack_start(sensors, False, False, 0)
            launch = Gtk.Button(label="Abrir no Q60")
            launch.connect("clicked", lambda _button: self.start_q60_display())
            q60_controls.pack_start(launch, False, False, 0)
            restore = Gtk.Button(label="Restaurar tela original")
            restore.connect("clicked", lambda _button: self.restore_q60_display())
            q60_controls.pack_start(restore, False, False, 0)
            parent.pack_start(q60_controls, False, False, 0)

        def refresh_data(self) -> None:
            self.status_label.set_text("Detectando dispositivos...")
            result = self.controller.refresh()
            self._render_data()
            self._set_status(result)

        def _render_data(self) -> None:
            self.rgb_store.clear()
            for index, device in enumerate(self.controller.devices):
                modes = ", ".join(device.get("modes", []))
                zones = ", ".join(device.get("zones", []))
                self.rgb_store.append([f"{index}: {device['name']} ({device.get('type')})", modes, zones])

            self.fan_store.clear()
            for index, fan in enumerate(self.controller.fans):
                self.fan_store.append([f"{index}: {fan['chip']} {fan['label']}", fan["rpm"], fan.get("pwm", "")])

            lines = [
                f"RGB: {len(self.controller.devices)} dispositivo(s)",
                f"Fans: {len(self.controller.fans)} canal(is)",
                f"Sensores: {len(self.controller.sensors)} leitura(s)",
                "",
            ]
            for device in self.controller.devices:
                lines.append(f"- {device['name']}: {', '.join(device.get('modes', [])) or 'sem modos'}")
            self.overview_buffer.set_text("\n".join(lines))
            screen_lines = []
            for screen in self.controller.screens:
                resolution = "?" if not screen.get("width") else f"{screen['width']}x{screen['height']}"
                screen_lines.append(f"{screen['kind']}: {screen['id']} — {resolution}")
            self.screen_buffer.set_text("\n".join(screen_lines) or "Nenhuma tela detectada nesta sessão gráfica.")
            q60 = self.controller.q60
            if q60.get("available"):
                q60_lines = [
                    f"Firmware: {q60.get('firmware', {}).get('text', '?')}",
                    f"Líquido: {q60.get('liquid_in_c', '?')}°C → {q60.get('liquid_out_c', '?')}°C",
                    f"Bomba: {q60.get('pump_rpm') or '?'} RPM", f"Modo: {q60.get('mode', '?')}",
                    f"Aviso: {q60.get('warning', 'nenhum')}",
                ]
                for port, devices in q60.get("channels", {}).items():
                    q60_lines.append(f"{port}: " + ", ".join(device.get("type", "?") for device in devices))
                self.q60_buffer.set_text("\n".join(q60_lines))
            else:
                self.q60_buffer.set_text("Controle serial Q60 indisponível: " + q60.get("error", "dispositivo não detectado"))

        def _on_rgb_select(self, selection) -> None:
            model, tree_iter = selection.get_selected()
            self.selected_device_index = model.get_path(tree_iter).get_indices()[0] if tree_iter else None

        def _on_fan_select(self, selection) -> None:
            model, tree_iter = selection.get_selected()
            self.selected_fan_index = model.get_path(tree_iter).get_indices()[0] if tree_iter else None

        def apply_selected_rgb(self) -> None:
            result = self.controller.apply_rgb(self.selected_device_index, self.color_entry.get_text(), self.brightness_spin.get_value_as_int(), self.mode_combo.get_active_text())
            self._set_status(result)

        def apply_all_rgb(self) -> None:
            result = self.controller.apply_rgb_all(self.color_entry.get_text(), self.brightness_spin.get_value_as_int(), self.mode_combo.get_active_text())
            self._set_status(result)

        def apply_fan_pwm(self) -> None:
            result = self.controller.set_fan_pwm(self.selected_fan_index, int(self.fan_pwm_scale.get_value()))
            self._set_status(result)

        def capture_screens(self) -> None:
            self._set_status(self.controller.capture_screens())

        def create_screen_theme(self) -> None:
            result = self.controller.create_screen_theme(
                self.screen_title_entry.get_text(), self.screen_background_entry.get_text(), self.screen_accent_entry.get_text(),
            )
            self._set_status(result)

        def apply_q60_pump(self) -> None:
            self._set_status(self.controller.q60_set_pump(int(self.q60_pump_scale.get_value())))

        def apply_q60_fans(self) -> None:
            self._set_status(self.controller.q60_set_fans(int(self.q60_fans_scale.get_value())))

        def apply_q60_rgb(self) -> None:
            self._set_status(self.controller.q60_set_rgb(self.color_entry.get_text()))

        def select_q60_media(self) -> None:
            filename = self.media_chooser.get_filename()
            if not filename:
                self._set_status(OperationResult(False, "Selecione uma imagem, GIF ou vídeo."))
                return
            self._set_status(self.controller.display_media(filename))

        def configure_q60_sensors(self) -> None:
            self._set_status(self.controller.display_sensors(
                self.screen_title_entry.get_text(), self.screen_background_entry.get_text(), self.screen_accent_entry.get_text(),
            ))

        def start_q60_display(self) -> None:
            self._set_status(self.controller.start_q60_display())

        def restore_q60_display(self) -> None:
            self._set_status(self.controller.restore_q60_display())

        def _set_status(self, result: OperationResult) -> None:
            prefix = "OK" if result.ok else "Erro"
            self.status_label.set_text(f"{prefix}: {result.message}")

    return HyteControlApp()


def main() -> None:
    import argparse
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    parser = argparse.ArgumentParser(description="Interface grafica HYTE Control")
    parser.add_argument("--self-test", action="store_true", help="Abre a janela, testa botoes com backend falso e fecha")
    args = parser.parse_args()

    initialized = Gtk.init_check()
    can_start_gtk = initialized[0] if isinstance(initialized, tuple) else bool(initialized)
    if not can_start_gtk:
        if args.self_test:
            print("GUI self-test SKIPPED: nenhuma sessão gráfica disponível.")
            return
        print("Não foi possível abrir a interface GTK: execute dentro de uma sessão gráfica.", file=sys.stderr)
        raise SystemExit(1)

    if args.self_test:
        class FakeService(ControlBackend):
            def scan(self) -> Dict[str, Any]:
                return {
                    "devices": [{"name": "HYTE THICC Q60", "type": "LED Strip", "modes": ["Direct"], "zones": ["Channel 0"]}],
                    "fans": [{"chip": "nct6779", "label": "fan2", "rpm": "3000", "pwm": "/tmp/pwm2"}],
                    "sensors": [("fan2", 3000.0)],
                }

            def apply_rgb(self, device: str, color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
                return OperationResult(True, f"Teste RGB {device} {color} {brightness} {mode}.")

            def apply_rgb_all(self, devices: List[Dict[str, Any]], color: str, brightness: Optional[int], mode: Optional[str]) -> OperationResult:
                return OperationResult(True, "Teste RGB todos.")

            def set_fan_pwm(self, pwm_path: str, value: int) -> OperationResult:
                return OperationResult(True, f"Teste PWM {value}.")

        window = create_app(FakeService())
        window.connect("destroy", Gtk.main_quit)
        window.show_all()

        def exercise_buttons() -> bool:
            window.selected_device_index = 0
            window.selected_fan_index = 0
            window.apply_selected_rgb()
            window.apply_all_rgb()
            window.apply_fan_pwm()
            window.destroy()
            return False

        from gi.repository import GLib

        GLib.timeout_add(200, exercise_buttons)
        Gtk.main()
        print("GUI self-test OK")
        return

    window = create_app()
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
