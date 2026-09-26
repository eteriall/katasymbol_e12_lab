import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import ImageChops, ImageFont
import qrcode

import katasymbol_e12_gui as gui
from katasymbol_e12 import prepare_print, render_text


class LabelsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.state_patch = patch.object(gui, "STATE_PATH", Path(cls.temp.name) / "state.json")
        cls.state_patch.start()
        cls.app = gui.E12Gui()
        cls.app.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.app.destroy()
        cls.state_patch.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.app.custom_qr_var.set(False)
        self.app.use_image_var.set(False)
        self.app.rotation_var.set(0)
        self.app.width_var.set(12)
        self.app.length_var.set(40)
        self.app.text_var.set("Hi")

    def test_font_size_and_family_change_raster(self):
        app = self.app
        app.font_size_var.set(16)
        small = app._current_label_image()
        app.font_size_var.set(32)
        large = app._current_label_image()
        self.assertIsNotNone(ImageChops.difference(small, large).getbbox())
        fonts = list(app.font_file_index)
        self.assertGreater(len(fonts), 1)
        app.font_family_var.set(fonts[0])
        first = app._current_label_image()
        self.assertTrue(any(self._different_font(first, name) for name in fonts[1:]))

    def _different_font(self, first, name):
        self.app.font_family_var.set(name)
        return ImageChops.difference(first, self.app._current_label_image()).getbbox() is not None

    def test_fallback_font_respects_size(self):
        original = ImageFont.truetype

        def bundled_only(path, *args, **kwargs):
            if not isinstance(path, io.BytesIO):
                raise OSError("No installed font")
            return original(path, *args, **kwargs)

        with patch.object(ImageFont, "truetype", side_effect=bundled_only):
            small = render_text("Hi", 12, 40, font_size=12)
            large = render_text("Hi", 12, 40, font_size=32)
        self.assertIsNotNone(ImageChops.difference(small, large).getbbox())

    def test_invalid_explicit_font_and_size(self):
        with self.assertRaises(OSError):
            render_text("Hi", 12, 40, "/missing/font.ttf", 20)
        with self.assertRaises(ValueError):
            render_text("Hi", 12, 40, font_size=0)

    def test_multiline_sync_and_persistence(self):
        app = self.app
        app.text_input.delete("1.0", "end")
        app.text_input.insert("1.0", "First\nSecond\n")
        app._text_edited()
        self.assertEqual(app.text_var.get(), "First\nSecond\n")
        app.custom_qr_var.set(True)
        app._save_state()
        self.assertEqual(json.loads(gui.STATE_PATH.read_text())["settings"]["text"], "First\nSecond\n")
        app.text_var.set("Changed")
        app._load_state()
        self.assertEqual(app.text_input.get("1.0", "end-1c"), "First\nSecond\n")
        self.assertTrue(app.custom_qr_var.get())

    def test_custom_qr_exact_payload_and_print_raster(self):
        app = self.app
        value = "WIFI:T:WPA;S:Example;P:example-password;;"
        app.text_var.set(value)
        app.custom_qr_var.set(True)
        counter = app.batch_next_var.get()
        expected = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4, box_size=1)
        expected.add_data(value)
        expected.make(fit=True)
        source = expected.make_image().convert("L")
        for rotation in (0, 90, 180, 270):
            app.rotation_var.set(rotation)
            image = app._current_label_image()
            scale = 96 // source.width
            size = source.width * scale
            crop = image.crop(((96-size)//2, (320-size)//2, (96-size)//2+size, (320-size)//2+size))
            restored = crop.rotate(rotation).resize(source.size, gui.Image.Resampling.NEAREST)
            self.assertIsNone(ImageChops.difference(restored, source).getbbox())
        app.address_var.set("test-only")
        expected_payload, _ = prepare_print(app._current_label_image(), app.density_var.get(), app.printhead_dots_var.get())
        received = []

        class Printer:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                pass

            async def print_compressed(self, compressed, speed, **kwargs):
                received.append(compressed)

        with patch.object(gui, "E12Ble", return_value=Printer()), patch.object(app, "submit", side_effect=lambda name, run: asyncio.run(run())):
            app.print_current()
        self.assertEqual(received, [expected_payload])
        self.assertEqual(app.batch_next_var.get(), counter)

    def test_qr_empty_and_too_large(self):
        self.app.custom_qr_var.set(True)
        for text in ("", "x" * 1500):
            self.app.text_var.set(text)
            with self.assertRaises(ValueError):
                self.app._current_label_image()

    def test_multiline_rotations_and_preview_match_print_source(self):
        app = self.app
        app.text_var.set("Hi\nE12")
        app.font_size_var.set(20)
        for rotation in (0, 90, 180, 270):
            app.rotation_var.set(rotation)
            image = app._current_label_image()
            self.assertEqual(image.size, (96, 320))
            self.assertIsNotNone(image.point(lambda p: 255-p).getbbox())
            with patch.object(app, "_draw_preview_image") as draw:
                app.update_preview()
            self.assertIsNone(ImageChops.difference(image, draw.call_args.args[1]).getbbox())

    def test_batch_counter_only_advances_on_success(self):
        app = self.app
        app.address_var.set("test-only")
        app.batch_prefix_var.set("TEST-")
        app.batch_next_var.set(7)
        with patch.object(app, "submit") as submit:
            app.print_next_qr()
        self.assertEqual(app.batch_next_var.get(), 7)
        submit.call_args.args[2]("TEST-7")
        self.assertEqual(app._batch_value(), "TEST-8")


if __name__ == "__main__":
    unittest.main()
