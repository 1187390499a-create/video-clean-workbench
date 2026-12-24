import io
from pathlib import Path
import tempfile
import unittest
from urllib.parse import quote

from videolab.media import MediaError
from videolab.phone import byte_range, receive_upload, upload_name


class PhoneTransferTests(unittest.TestCase):
    def test_upload_keeps_unicode_names_in_separate_directories(self):
        name = upload_name(quote("测试视频.MOV"))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = receive_upload(directory, name, 3, io.BytesIO(b"one"))
            second = receive_upload(directory, name, 3, io.BytesIO(b"two"))
            self.assertEqual(first.name, second.name)
            self.assertNotEqual(first.parent, second.parent)
            self.assertEqual(first.read_bytes(), b"one")
            self.assertEqual(second.read_bytes(), b"two")

    def test_truncated_upload_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaises(MediaError):
                receive_upload(directory, "clip.mp4", 10, io.BytesIO(b"short"))
            self.assertEqual(list(directory.iterdir()), [])

    def test_upload_names_do_not_accept_path_or_device_names(self):
        for name in ("../other.mp4", "a\\b.mov", "NUL.mp4", "clip.exe"):
            with self.subTest(name=name), self.assertRaises(MediaError):
                upload_name(quote(name))

    def test_download_supports_bounded_and_suffix_ranges(self):
        self.assertEqual(byte_range(None, 100), (0, 99, False))
        self.assertEqual(byte_range("bytes=0-10", 100), (0, 10, True))
        self.assertEqual(byte_range("bytes=-7", 100), (93, 99, True))
        self.assertEqual(byte_range("bytes=96-180", 100), (96, 99, True))
        with self.assertRaises(ValueError):
            byte_range("bytes=150-", 100)


if __name__ == "__main__":
    unittest.main()
