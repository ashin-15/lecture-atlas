import os
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

from lecture_atlas import DATA_FORMAT
from lecture_atlas.library import Library
from lecture_atlas.photos import MAX_LONG_SIDE, MAX_PHOTOS_PER_LECTURE
from lecture_atlas.server import serve


def _make_pixbuf(width: int, height: int, rgba: int = 0x112233FF, alpha: bool = False):
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, alpha, 8, width, height)
    pb.fill(rgba)
    return pb


def _inject_exif_app1(jpeg_bytes: bytes, *, orientation: int | None = None, include_gps: bool = False) -> bytes:
    """Insert a minimal little-endian EXIF APP1 segment right after the JPEG SOI marker."""
    assert jpeg_bytes.startswith(b"\xff\xd8")
    entries = []
    extra = bytearray()
    if orientation is not None:
        # Tag 0x0112 (Orientation), SHORT (3), count 1
        entries.append(struct.pack("<HHII", 0x0112, 3, 1, orientation))
    gps_ifd_bytes = b""
    if include_gps:
        # Build a tiny GPS IFD with GPSLatitudeRef='N' and GPSLongitudeRef='E' plus marker bytes.
        gps_entries = [
            struct.pack("<HHI4s", 0x0001, 2, 2, b"N\x00\x00\x00"),
            struct.pack("<HHI4s", 0x0003, 2, 2, b"E\x00\x00\x00"),
        ]
        gps_ifd_bytes = struct.pack("<H", len(gps_entries)) + b"".join(gps_entries) + struct.pack("<I", 0)
        gps_offset = 8 + 2 + (len(entries) + 1) * 12 + 4
        # Tag 0x8825 (GPSInfoIFDPointer), LONG (4), count 1
        entries.append(struct.pack("<HHII", 0x8825, 4, 1, gps_offset))
        extra.extend(gps_ifd_bytes)

    tiff = bytearray(b"II\x2a\x00" + struct.pack("<I", 8))
    tiff.extend(struct.pack("<H", len(entries)))
    for entry in entries:
        tiff.extend(entry)
    tiff.extend(struct.pack("<I", 0))
    tiff.extend(extra)

    payload = b"Exif\x00\x00" + bytes(tiff)
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return jpeg_bytes[:2] + segment + jpeg_bytes[2:]


def _image_dimensions(path: Path) -> tuple[int, int]:
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    fmt, w, h = GdkPixbuf.Pixbuf.get_file_info(str(path))
    assert fmt is not None
    return w, h


class PhotoStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib_dir = self.root / "library"
        self.originals = self.root / "originals"
        self.originals.mkdir()
        self.library = Library(self.lib_dir)
        self.lecture_id = self.library.catalog()[0]["id"]

    def tearDown(self):
        self.tmp.cleanup()

    def _recorded_format(self) -> str:
        with self.library.connect() as db:
            return db.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()[0]

    def _write_png(self, name: str, width: int, height: int, rgba: int = 0x204080FF, alpha: bool = False) -> Path:
        path = self.originals / name
        _make_pixbuf(width, height, rgba=rgba, alpha=alpha).savev(str(path), "png", [], [])
        return path

    def test_data_format_stays_1_until_photo_is_added_and_survives_restart(self):
        # Intent: LEA-124 part 1 raises DATA_FORMAT to 3 only once a library holds a photo; photos persist.
        self.assertEqual(DATA_FORMAT, 3)
        self.assertEqual(self._recorded_format(), "1")

        p1 = self._write_png("board1.png", 640, 480)
        p2 = self._write_png("board2.png", 800, 600)
        added = self.library.add_photos(self.lecture_id, [p1, p2])
        self.assertEqual(len(added), 2)
        self.assertEqual([p["position"] for p in added], [0, 1])
        self.assertEqual(self._recorded_format(), "3")

        reopened = Library(self.lib_dir)
        persisted = reopened.photos(self.lecture_id)
        self.assertEqual([p["id"] for p in persisted], [p["id"] for p in added])
        for item in persisted:
            stored = reopened.photo_file(item["id"])
            self.assertIsNotNone(stored)
            self.assertTrue(stored.is_file())
            self.assertEqual(stored.suffix, ".jpg")
            self.assertNotIn("filename", item)

    def test_sideways_photo_is_saved_upright_and_location_metadata_is_stripped(self):
        # Intent: LEA-124 part 1 applies orientation, caps long side at 2,000 px, and strips location data.
        raw_jpg = self.originals / "raw.jpg"
        _make_pixbuf(3000, 1500, rgba=0x336699FF).savev(str(raw_jpg), "jpeg", ["quality"], ["90"])
        sideways_gps = _inject_exif_app1(raw_jpg.read_bytes(), orientation=6, include_gps=True)
        self.assertIn(b"Exif\x00\x00", sideways_gps)
        self.assertIn(b"\x25\x88", sideways_gps)  # little-endian 0x8825 GPS IFD tag

        source = self.originals / "phone.jpg"
        source.write_bytes(sideways_gps)

        added = self.library.add_photos(self.lecture_id, [source])
        stored = self.library.photo_file(added[0]["id"])
        self.assertIsNotNone(stored)

        w, h = _image_dimensions(stored)
        # Orientation 6 rotates 3000x1500 to portrait 1500x3000, then capped to 1000x2000.
        self.assertEqual((w, h), (1000, MAX_LONG_SIDE))

        saved_bytes = stored.read_bytes()
        self.assertTrue(saved_bytes.startswith(b"\xff\xd8\xff"))
        self.assertNotIn(b"Exif\x00\x00", saved_bytes)
        self.assertNotIn(b"\xff\xe1", saved_bytes)

    def test_transparent_png_saves_as_readable_jpeg(self):
        # Intent: LEA-124 part 1 supports PNG note photos including transparency.
        source = self._write_png("ink.png", 400, 300, rgba=0x00000000, alpha=True)
        added = self.library.add_photos(self.lecture_id, [source])
        stored = self.library.photo_file(added[0]["id"])
        self.assertIsNotNone(stored)
        self.assertEqual(_image_dimensions(stored), (400, 300))
        self.assertTrue(stored.read_bytes().startswith(b"\xff\xd8\xff"))

    def test_broken_file_saves_nothing_and_explains_why(self):
        # Intent: LEA-124 part 1 requires a broken file to save nothing and say why.
        good = self._write_png("good.png", 320, 240)
        broken = self.originals / "corrupt.jpg"
        broken.write_bytes(b"not a real image at all")

        with self.assertRaisesRegex(ValueError, r"corrupt\.jpg"):
            self.library.add_photos(self.lecture_id, [good, broken])

        self.assertEqual(self.library.photos(self.lecture_id), [])
        self.assertEqual(list(self.lib_dir.glob("*.jpg")), [])
        self.assertEqual(self._recorded_format(), "1")

    def test_twenty_photo_limit_is_enforced(self):
        # Intent: LEA-124 caps note photos at 20 per lecture.
        files = [self._write_png(f"p{i}.png", 64, 64) for i in range(MAX_PHOTOS_PER_LECTURE + 1)]
        added = self.library.add_photos(self.lecture_id, files[:MAX_PHOTOS_PER_LECTURE])
        self.assertEqual(len(added), MAX_PHOTOS_PER_LECTURE)
        with self.assertRaisesRegex(ValueError, "20"):
            self.library.add_photos(self.lecture_id, [files[-1]])
        self.assertEqual(len(self.library.photos(self.lecture_id)), MAX_PHOTOS_PER_LECTURE)

    def test_http_serves_photos_by_id_only(self):
        # Intent: LEA-124 part 1 serves photos from server.py by id only.
        source = self._write_png("serve.png", 200, 150)
        added = self.library.add_photos(self.lecture_id, [source])
        photo_id = added[0]["id"]
        opener = build_opener(ProxyHandler({}))

        with serve(self.library) as url:
            with opener.open(f"{url}photos/{self.lecture_id}") as resp:
                import json

                items = json.loads(resp.read().decode())
            self.assertEqual([i["id"] for i in items], [photo_id])

            with opener.open(f"{url}photo/{photo_id}") as resp:
                self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
                body = resp.read()
                self.assertTrue(body.startswith(b"\xff\xd8\xff"))

            for bad in (f"photo/{photo_id}.jpg", "photo/../library.sqlite3", "photo/" + "0" * 32):
                with self.assertRaises(HTTPError) as ctx:
                    opener.open(f"{url}{bad}")
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()

    def test_delete_photo_and_delete_lecture_remove_copies_and_keep_originals(self):
        # Intent: LEA-124 part 1 removes photo copies through ownership checks and leaves originals intact.
        orig1 = self._write_png("keep1.png", 120, 90)
        orig2 = self._write_png("keep2.png", 120, 90)
        added = self.library.add_photos(self.lecture_id, [orig1, orig2])
        copy1 = self.library.photo_file(added[0]["id"])
        copy2 = self.library.photo_file(added[1]["id"])
        self.assertTrue(copy1.is_file() and copy2.is_file())

        removed = self.library.delete_photo(self.lecture_id, added[0]["id"])
        self.assertEqual(removed["cleanup_status"], "deleted")
        self.assertFalse(copy1.exists())
        self.assertTrue(orig1.is_file())
        self.assertEqual(len(self.library.photos(self.lecture_id)), 1)

        deleted = self.library.delete_lecture(self.lecture_id)
        self.assertEqual(deleted["status"], "deleted")
        self.assertTrue(deleted["had_photos"])
        self.assertEqual(deleted["cleanup_status"], "deleted")
        self.assertFalse(copy2.exists())
        self.assertTrue(orig2.is_file())

    def test_delete_lecture_refuses_hardlinked_photo_copy(self):
        # Intent: photo cleanup uses the same ownership checks as replay audio.
        orig = self._write_png("linked.png", 100, 100)
        added = self.library.add_photos(self.lecture_id, [orig])
        copy = self.library.photo_file(added[0]["id"])
        hardlink = self.root / "elsewhere.jpg"
        os.link(copy, hardlink)

        deleted = self.library.delete_lecture(self.lecture_id)
        self.assertEqual(deleted["cleanup_status"], "refused")
        self.assertTrue(copy.exists())
        hardlink.unlink()

        summary = self.library.retry_pending_cleanups()
        self.assertIn(copy.name, summary["cleaned"])
        self.assertFalse(copy.exists())


if __name__ == "__main__":
    unittest.main()
