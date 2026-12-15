import os
import time
import unittest
import tempfile
import shutil
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zz.cli import _WorkingStatus, _edit_prompt_in_editor, expand_at_mentions

class TestCliInput(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp())
        self.root = self.test_dir

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_expand_at_mentions_missing(self):
        text = "Hello @user@host and @missing.txt"
        result = expand_at_mentions(text, self.root)
        self.assertEqual(result, text)

    def test_expand_at_mentions_file(self):
        file_path = self.root / "test.txt"
        content = "line1\nline2\nline3\nline4\nline5"
        file_path.write_text(content)
        
        # Full file
        text = "See @test.txt"
        result = expand_at_mentions(text, self.root)
        self.assertIn("[attached @test.txt lines 1-5]", result)
        self.assertIn("1\tline1", result)
        self.assertIn("5\tline5", result)

        # Range 2-4
        text = "See @test.txt:2-4"
        result = expand_at_mentions(text, self.root)
        self.assertIn(f"[attached @test.txt:2-4 lines 2-4]", result)
        self.assertIn("2\tline2", result)
        self.assertIn("4\tline4", result)
        self.assertNotIn("1\tline1", result)
        self.assertNotIn("5\tline5", result)

        # Reversed range 4-2
        text = "See @test.txt:4-2"
        result = expand_at_mentions(text, self.root)
        self.assertIn(f"[attached @test.txt:4-2 lines 2-4]", result)
        self.assertIn("2\tline2", result)
        self.assertIn("4\tline4", result)

        # Out of range
        text = "See @test.txt:1-99999"
        result = expand_at_mentions(text, self.root)
        self.assertIn(f"[attached @test.txt:1-99999 lines 1-5]", result)

    def test_expand_at_mentions_binary(self):
        bin_path = self.root / "binary.bin"
        bin_path.write_bytes(b"some data\x00more data")
        
        text = "See @binary.bin"
        result = expand_at_mentions(text, self.root)
        self.assertIn("[skipped binary file @binary.bin", result)

    def test_expand_at_mentions_budget(self):
        # Create a large file
        large_file = self.root / "large.txt"
        large_content = "A" * 10000
        large_file.write_text(large_content)
        
        # Small budget
        text = "See @large.txt"
        # budget = 100 chars
        result = expand_at_mentions(text, self.root, max_total_chars=100)
        self.assertIn("[skipped @large.txt: per-turn @path budget reached]", result)

        # Budget that allows partial
        text = "See @large.txt"
        # budget = 5000 chars
        result = expand_at_mentions(text, self.root, max_total_chars=5000)
        self.assertIn("[attachment truncated by per-turn @path budget]", result)

    def test_expand_at_mentions_dir(self):
        dir_path = self.root / "my_dir"
        dir_path.mkdir()
        (dir_path / "file1.txt").write_text("1")
        (dir_path / "subdir").mkdir()
        (dir_path / "subdir" / "file2.txt").write_text("2")
        
        text = "See @my_dir"
        result = expand_at_mentions(text, self.root)
        self.assertIn("[attached dir @my_dir]", result)
        self.assertIn("file1.txt", result)
        self.assertIn("subdir/", result)

    def test_edit_prompt_in_editor(self):
        def fake_run(cmd, **_kw):
            Path(cmd[-1]).write_text("line one\nline two\n")
            return type("R", (), {"returncode": 0})()

        with patch.dict(os.environ, {"EDITOR": "true"}):
            with patch("zz.cli.subprocess.run", side_effect=fake_run):
                self.assertEqual(_edit_prompt_in_editor("seed"), "line one\nline two")

        def fake_empty(cmd, **_kw):
            Path(cmd[-1]).write_text("   \n")
            return type("R", (), {"returncode": 0})()

        with patch.dict(os.environ, {"EDITOR": "true"}):
            with patch("zz.cli.subprocess.run", side_effect=fake_empty):
                self.assertIsNone(_edit_prompt_in_editor())

    def test_working_status_prints_and_stops(self):
        buf = StringIO()
        st = _WorkingStatus(delay=0.05)
        with patch("zz.cli.sys.stderr", buf):
            st.start("Working...")
            time.sleep(0.15)
            st.stop()
        self.assertIn("Working...", buf.getvalue())

if __name__ == "__main__":
    unittest.main()
