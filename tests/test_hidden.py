from collections import Counter
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from videolab.hidden import apply_edits, identified_file, record_sei, sei_messages, tag_edits
from videolab.perceptual import find_flash, qr_hits


class HiddenDataTests(unittest.TestCase):
    def test_vid_patch_preserves_mixed_sei_and_unknown_payload(self):
        uuid = bytes.fromhex("12345678123412341234123456789abc")
        unrelated = b"\xb5\x00\x31test"
        vid = uuid + b'{"vid":"v030-test-clip"}\0'
        opaque = uuid + b"\xffvid=opaque-value"
        rbsp = b"".join(bytes((kind, len(payload))) + payload
                        for kind, payload in [(4, unrelated), (5, vid), (5, opaque)]) + b"\x80"
        edits = []
        result = {"private_sei": 0}
        uuids = Counter()
        record_sei(rbsp, 0, result, uuids, edits)
        self.assertEqual(uuids[uuid.hex()], 2)
        self.assertEqual([edit.category for edit in edits], ["SEI VID"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sei.bin"
            path.write_bytes(rbsp)
            apply_edits(path, edits)
            patched = path.read_bytes()
        self.assertEqual(len(rbsp), len(patched))
        messages = [(kind, patched[left:right]) for kind, left, right in sei_messages(patched)]
        self.assertEqual(messages[0], (4, unrelated))
        self.assertEqual(messages[2], (5, opaque))
        self.assertEqual(messages[1][1][:16], uuid)
        self.assertNotIn(b"v030-test-clip", messages[1][1])

    def test_named_id_and_json_id(self):
        self.assertEqual(tag_edits(b"v030-test", 8, b"videoId")[0].offset, 8)
        content = b'{"noteId":"123-test"}'
        edit = tag_edits(content, 0)[0]
        self.assertEqual(content[edit.offset:edit.offset + len(edit.before)], b"123-test")

    def test_zip_requires_a_valid_directory(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("example.txt", "fixture")
        self.assertEqual(identified_file(buffer.getvalue()), "ZIP")
        self.assertIsNone(identified_file(buffer.getvalue()[:-10]))

    def test_flash_requires_a_return_to_the_previous_image(self):
        dark = bytes(100)
        light = bytes([255]) * 100
        self.assertEqual(find_flash([dark, light, dark], 25, 0), [0.04])
        self.assertEqual(find_flash([dark, light, light], 25, 0), [])

    def test_qr_report_has_coordinates_and_excludes_payload(self):
        lines = ["frame:0    pts:0    pts_time:0", "lavfi.quirc.0.payload=ignored"]
        for index, (x, y) in enumerate([(10, 20), (30, 20), (30, 40), (10, 40)]):
            lines.extend([f"lavfi.quirc.0.corner.{index}.x={x}", f"lavfi.quirc.0.corner.{index}.y={y}"])
        result = qr_hits("\n".join(lines).encode(), 2, 100, 100)
        self.assertEqual(result, [{"time": 2.0, "region": [0.1, 0.2, 0.2, 0.2]}])


if __name__ == "__main__":
    unittest.main()
