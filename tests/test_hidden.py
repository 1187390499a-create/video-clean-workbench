from collections import Counter
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from videolab.hidden import XIAOHONGSHU_HEVC, apply_edits, identified_file, record_sei, sei_messages, tag_edits, xhs_metadata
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

    def test_xiaohongshu_marker_can_become_equal_length_sei_filler(self):
        ordinary = XIAOHONGSHU_HEVC + b'{"vid":"v030-test","platform":"xiaohongshu"}\0'
        opaque = XIAOHONGSHU_HEVC + b'\xfe\xfd\xfc'
        signed_metadata = XIAOHONGSHU_HEVC + b'{"signature":"123456"}'
        unrelated = b"\xb5\x00\x31test"
        messages = [(5, ordinary), (5, opaque), (5, signed_metadata), (4, unrelated)]
        rbsp = b"".join(bytes((kind, len(payload))) + payload for kind, payload in messages) + b"\x80"
        patches = []
        record_sei(rbsp, 0, {"private_sei": 0}, Counter(), patches)
        self.assertEqual([patch.category for patch in patches], ["小红书 SEI 标记"])
        patch = patches[0]
        result = rbsp[:patch.offset] + patch.replacement + rbsp[patch.offset + len(patch.before):]
        actual = [(kind, result[start:end]) for kind, start, end in sei_messages(result)]
        self.assertEqual(len(result), len(rbsp))
        self.assertEqual(actual[0], (3, b"\xff" * len(ordinary)))
        self.assertEqual(actual[1:], messages[1:])

    def test_xiaohongshu_encoder_version_string_is_plain_metadata(self):
        text = (b" Encoder. Copyright (c) 2022. All rights reserved. Version 3.0."
                b" preset18 keyint150 rc=CRF 29.50 ")
        self.assertTrue(xhs_metadata(text))
        self.assertFalse(xhs_metadata(text + b" signature=example"))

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
