import base64
import io
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
from uuid import UUID

from PIL import Image

from yuri.ai.images import ImageGenerationError, generate_image, list_generated_images, save_generated_image
from yuri.config import Settings


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), "navy").save(buffer, "PNG")
    return buffer.getvalue()


class ImageGenerationTests(unittest.TestCase):
    @mock.patch("yuri.ai.images.image_key")
    def test_invalid_options_fail_before_reading_credentials(self, key):
        with self.assertRaisesRegex(ImageGenerationError, "GPT Image model"):
            generate_image("A prompt", "local-model", "1024x1024")
        with self.assertRaisesRegex(ImageGenerationError, "Square, Landscape or Portrait"):
            generate_image("A prompt", "gpt-image-2", "1x1")
        key.assert_not_called()

    @mock.patch("yuri.ai.images.build_opener")
    @mock.patch("yuri.ai.images.image_key", return_value="")
    def test_missing_key_does_not_make_a_request(self, _key, opener):
        with self.assertRaisesRegex(ImageGenerationError, "OPENAI_API_KEY"):
            generate_image("An image", "gpt-image-2.6-sunburst", "1024x1024")
        opener.assert_not_called()

    @mock.patch("yuri.ai.images.build_opener")
    @mock.patch("yuri.ai.images.image_key", return_value="test-secret")
    def test_official_endpoint_returns_a_png_and_sends_only_image_fields(self, _key, opener):
        png = png_bytes()
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"data": [{"b64_json": base64.b64encode(png).decode()}]}).encode()

        result = generate_image(" An image ", "gpt-image-2.6-sunburst", "1024x1024")
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(result, png)
        self.assertEqual(request.full_url, "https://api.openai.com/v1/images/generations")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
        self.assertEqual(json.loads(request.data), {
            "prompt": "An image", "model": "gpt-image-2.6-sunburst", "size": "1024x1024",
            "quality": "medium", "n": 1, "output_format": "png",
        })

    @mock.patch("yuri.ai.images.build_opener")
    @mock.patch("yuri.ai.images.image_key", return_value="test-secret")
    def test_api_and_connection_errors_produce_no_image_and_hide_response_details(self, _key, opener):
        connection = opener.return_value
        for code, error, expected in [
            (401, "invalid_api_key", "rejected"),
            (400, "model_not_found", "unavailable"),
            (429, "insufficient_quota", "credit"),
            (403, "access_denied", "verification"),
            (400, [], "declined"),
        ]:
            with self.subTest(code=code):
                body = json.dumps({"error": {"code": error, "message": "test-secret"}}).encode()
                connection.open.side_effect = HTTPError("https://api.openai.com/", code, "", {}, io.BytesIO(body))
                with self.assertRaisesRegex(ImageGenerationError, expected) as caught:
                    generate_image("A prompt", "gpt-image-2", "1024x1024")
                self.assertNotIn("test-secret", str(caught.exception))
        connection.open.side_effect = URLError("offline")
        with self.assertRaisesRegex(ImageGenerationError, "internet connection"):
            generate_image("A prompt", "gpt-image-2", "1024x1024")
        connection.open.side_effect = None
        response = connection.open.return_value.__enter__.return_value
        response.read.return_value = b'{"data":[{"b64_json":"ZmFrZQ=="}]}'
        with self.assertRaisesRegex(ImageGenerationError, "valid PNG"):
            generate_image("A prompt", "gpt-image-2", "1024x1024")

    def test_gallery_saves_unique_files_and_reopens_from_configured_folder(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            settings = Settings(database_path=root / "state.db", image_directory=root / "Default")
            self.assertEqual(settings.image_gallery(), root / "Default")
            settings.set_image_gallery(root / "Artwork")
            target = settings.image_gallery()
            png = png_bytes()
            first = save_generated_image(target, png)
            second = save_generated_image(target, png)
            (target / "unrelated.png").write_bytes(png)
            self.assertTrue(target.samefile(root / "Artwork"))
            self.assertNotEqual(first, second)
            self.assertEqual(set(list_generated_images(target)), {first, second})
            self.assertEqual(first.read_bytes(), png)

    def test_save_never_overwrites_a_name_collision(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            existing = directory / "yuri-20261207-113000-111111111111.png"
            existing.write_bytes(b"Existing file")
            with mock.patch("yuri.ai.images.datetime") as clock, mock.patch(
                "yuri.ai.images.uuid4", side_effect=[UUID(hex="1" * 32), UUID(hex="2" * 32)],
            ):
                clock.now.return_value = datetime(2026, 12, 7, 11, 30)
                saved = save_generated_image(directory, png_bytes())
            self.assertEqual(existing.read_bytes(), b"Existing file")
            self.assertTrue(saved.name.endswith("222222222222.png"))
            self.assertFalse(list(directory.glob(".yuri-image-*")))

    def test_failed_flush_leaves_no_gallery_entry_or_partial_file(self):
        with TemporaryDirectory() as folder, mock.patch("yuri.ai.images.os.fsync", side_effect=OSError):
            directory = Path(folder)
            with self.assertRaises(OSError):
                save_generated_image(directory, png_bytes())
            self.assertEqual(list(directory.iterdir()), [])
            invalid_folder = directory / "file.txt"
            invalid_folder.touch()
            with self.assertRaises(OSError):
                save_generated_image(invalid_folder, png_bytes())
