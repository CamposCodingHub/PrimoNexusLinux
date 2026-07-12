import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'app.py'

sys.path.insert(0, str(ROOT))
import app
import gui


class HyteControlTests(unittest.TestCase):
    def test_help_runs(self):
        result = subprocess.run([sys.executable, str(APP), '--help'], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn('Controle HYTE THICC Q60', result.stdout)

    def test_profile_selection(self):
        config = {
            'profiles': {
                'jogo': {'color': 'FF0000', 'brightness': 100, 'mode': 'rainbow'},
                'filme': {'color': '00AAFF', 'brightness': 60, 'mode': 'breathing'},
                'silencio': {'color': '00FF00', 'brightness': 30, 'mode': 'static'},
            },
            'thresholds': {'jogo': 75, 'filme': 55, 'silencio': 45},
        }
        self.assertEqual(app.select_profile(80, config)['color'], 'FF0000')
        self.assertEqual(app.select_profile(60, config)['color'], '00AAFF')
        self.assertEqual(app.select_profile(40, config)['color'], '00FF00')

    def test_profile_aliases(self):
        self.assertEqual(app.normalize_profile_name('jogo'), 'jogo')
        self.assertEqual(app.normalize_profile_name('JOGO'), 'jogo')
        self.assertEqual(app.normalize_profile_name('silêncio'), 'silencio')

    def test_parse_openrgb_devices(self):
        output = """0: Mouse RGB
  Type:           Mouse
  Location:       HID: /dev/hidraw2
  Modes: [Static] Wave Breathing
  Zones: Mouse

1: HYTE THICC Q60
  Type:           LED Strip
  Location:       /dev/ttyACM0
  Modes: [Direct]
  Zones: 'Channel 0' 'Channel 1'
"""
        devices = app.parse_openrgb_devices(output)
        self.assertEqual(devices[0]['name'], 'Mouse RGB')
        self.assertEqual(devices[0]['modes'], ['Static', 'Wave', 'Breathing'])
        self.assertEqual(devices[1]['name'], 'HYTE THICC Q60')
        self.assertEqual(devices[1]['zones'], ['Channel 0', 'Channel 1'])

    def test_choose_mode_skips_unsupported_mode(self):
        device = {'modes': ['Direct']}
        self.assertIsNone(app.choose_mode(device, 'static'))

    def test_set_fan_pwm_writes_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwm = Path(tmp) / 'pwm1'
            pwm.write_text('0', encoding='utf-8')
            app.set_fan_pwm(str(pwm), 200)
            self.assertEqual(pwm.read_text(encoding='utf-8'), '200')

    def test_set_fan_pwm_rejects_invalid_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            pwm = Path(tmp) / 'pwm1'
            pwm.write_text('0', encoding='utf-8')
            with self.assertRaises(ValueError):
                app.set_fan_pwm(str(pwm), 300)

    def test_parse_xrandr_outputs(self):
        output = """DP-1 connected primary 1920x1080+0+0 (normal left inverted right x axis y axis)
HDMI-1 disconnected (normal left inverted right x axis y axis)
HDMI-2 connected 2560x1440+1920+0 (normal left inverted right x axis y axis)
"""
        displays = app.parse_xrandr_outputs(output)
        self.assertEqual([display['id'] for display in displays], ['DP-1', 'HDMI-2'])
        self.assertEqual(displays[1]['width'], 2560)
        self.assertEqual(displays[1]['x'], 1920)

    def test_create_screen_theme(self):
        with tempfile.TemporaryDirectory() as tmp:
            theme = app.create_screen_theme('meu painel', 'Olá <PC>', '10131A', '00AAFF', 480, 480, Path(tmp))
            self.assertEqual(theme.name, 'meu-painel.svg')
            content = theme.read_text(encoding='utf-8')
            self.assertIn('Olá &lt;PC&gt;', content)
            self.assertIn('#00AAFF', content)

    def test_screen_theme_rejects_invalid_color(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                app.create_screen_theme('x', 'x', 'nope', '00AAFF', 480, 480, Path(tmp))


class FakeService:
    def __init__(self):
        self.rgb_calls = []
        self.rgb_all_calls = []
        self.fan_calls = []

    def scan(self):
        return {
            'devices': [
                {'name': 'Mouse RGB', 'type': 'Mouse', 'modes': ['Static'], 'zones': ['Mouse']},
                {'name': 'HYTE THICC Q60', 'type': 'LED Strip', 'modes': ['Direct'], 'zones': ['Channel 0']},
            ],
            'fans': [{'chip': 'nct6779', 'label': 'fan2', 'rpm': '3000', 'pwm': '/tmp/pwm2'}],
            'sensors': [('fan2', 3000.0)],
        }

    def apply_rgb(self, device, color, brightness, mode):
        self.rgb_calls.append((device, color, brightness, mode))
        return gui.OperationResult(True, 'ok')

    def apply_rgb_all(self, devices, color, brightness, mode):
        self.rgb_all_calls.append((devices, color, brightness, mode))
        return gui.OperationResult(True, 'ok')

    def set_fan_pwm(self, pwm_path, value):
        self.fan_calls.append((pwm_path, value))
        return gui.OperationResult(True, 'ok')


class GuiControllerTests(unittest.TestCase):
    def test_controller_refresh_and_rgb_button_action(self):
        service = FakeService()
        controller = gui.AppController(service)
        self.assertTrue(controller.refresh().ok)
        result = controller.apply_rgb(0, 'FF0000', 80, 'static')
        self.assertTrue(result.ok)
        self.assertEqual(service.rgb_calls, [('Mouse RGB', 'FF0000', 80, 'static')])

    def test_controller_skips_unsupported_q60_mode(self):
        service = FakeService()
        controller = gui.AppController(service)
        controller.refresh()
        result = controller.apply_rgb(1, '00AAFF', 60, 'static')
        self.assertTrue(result.ok)
        self.assertEqual(service.rgb_calls, [('HYTE THICC Q60', '00AAFF', 60, None)])

    def test_controller_apply_all_and_fan_action(self):
        service = FakeService()
        controller = gui.AppController(service)
        controller.refresh()
        self.assertTrue(controller.apply_rgb_all('00AAFF', 60, 'static').ok)
        self.assertEqual(len(service.rgb_all_calls[0][0]), 2)
        self.assertTrue(controller.set_fan_pwm(0, 128).ok)
        self.assertEqual(service.fan_calls, [('/tmp/pwm2', 128)])


if __name__ == '__main__':
    unittest.main()
