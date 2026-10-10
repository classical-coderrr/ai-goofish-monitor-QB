"""Private image attachment processing and ownership tests."""

import io
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from PIL import Image

from src.prompt_workflow import WorkflowError
from src.workflow_assets import MAX_UPLOAD_BYTES, WorkflowAssetStore

ROOT = Path(__file__).resolve().parents[1]
TEMP = ROOT / ".tmp" / "prompt-workflow" / "image-assets" / "unit"


def jpeg_with_orientation():
    source = io.BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (2400, 1200), color=(200, 40, 70)).save(source, format="JPEG", exif=exif)
    return source.getvalue()


class WorkflowAssetTests(unittest.TestCase):
    def setUp(self):
        TEMP.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=TEMP)
        self.store = WorkflowAssetStore(Path(self.temp.name) / "state" / "prompt_workflows")

    def tearDown(self):
        self.temp.cleanup()

    def test_keeps_original_and_strips_exif_from_oriented_model_copy(self):
        original = jpeg_with_orientation()
        attachment = self.store.create("owner-a", "mardi.jpg", "image/jpeg", original)
        saved, original_path, model_path = self.store.get("owner-a", attachment["id"])
        self.assertEqual(original_path.read_bytes(), original)
        self.assertEqual(saved["original_sha256"], attachment["original_sha256"])
        with Image.open(model_path) as model:
            self.assertEqual(model.size, (1024, 2048))
            self.assertFalse(model.getexif().get(274))
        self.assertLessEqual(saved["model_size"][0], 2048)
        with self.assertRaises(FileNotFoundError):
            self.store.get("owner-b", attachment["id"])

    def test_rejects_extension_mime_pixel_and_size_spoofing(self):
        png = io.BytesIO()
        Image.new("RGB", (2, 2)).save(png, format="PNG")
        data = png.getvalue()
        with self.assertRaises(WorkflowError):
            self.store.create("owner-a", "spoof.jpg", "image/png", data)
        with self.assertRaises(WorkflowError):
            self.store.create("owner-a", "spoof.png", "image/jpeg", data)
        huge = bytearray(data)
        struct.pack_into(">II", huge, 16, 7100, 7100)
        struct.pack_into(">I", huge, 29, zlib.crc32(huge[12:29]) & 0xFFFFFFFF)
        with self.assertRaisesRegex(WorkflowError, "5000万"):
            self.store.create("owner-a", "huge.png", "image/png", bytes(huge))
        with self.assertRaises(WorkflowError):
            self.store.create("owner-a", "large.png", "image/png", b"x" * (MAX_UPLOAD_BYTES + 1))
        with self.assertRaises(WorkflowError):
            self.store.create("owner-a", "corrupt.png", "image/png", b"not an image")

    def test_referenced_history_prevents_attachment_deletion(self):
        attachment = self.store.create("owner-a", "tag.png", "image/png", image_bytes())
        record = {"id": "00000000-0000-0000-0000-000000000001", "created_at": "now", "attachments": [attachment]}
        from src.prompt_workflow import WorkflowStore
        WorkflowStore(self.store.root).write("owner-a", "runs", record)
        self.assertTrue(self.store.referenced("owner-a", attachment["id"]))
        self.assertFalse(self.store.referenced("owner-b", attachment["id"]))


def image_bytes():
    source = io.BytesIO()
    Image.new("RGB", (12, 9), color=(220, 30, 45)).save(source, format="PNG")
    return source.getvalue()


if __name__ == "__main__":
    unittest.main()
