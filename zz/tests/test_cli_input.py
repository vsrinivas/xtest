import datetime as dt
import os
import time
import unittest
import tempfile
import shutil
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zz.cli import _WorkingStatus, _edit_prompt_in_editor, _load_prompt_text, _system_prompt, expand_at_mentions, main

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

    def test_system_prompt_includes_datetime(self):
        fixed = dt.datetime(2026, 12, 15, 20, 34, 19, tzinfo=dt.timezone.utc)
        with patch("zz.cli.format_context_block", return_value=""):
            prompt = _system_prompt(str(self.root), now=fixed)
        self.assertIn("Current date and time: 2026-12-15 20:34:19 UTC (Tuesday).", prompt)
        self.assertIn(f"Current working directory: {self.root}", prompt)
        self.assertIn("edit_file", prompt)

    def test_system_prompt_read_only(self):
        fixed = dt.datetime(2026, 12, 15, 20, 34, 19, tzinfo=dt.timezone.utc)
        with patch("zz.cli.format_context_block", return_value=""):
            prompt = _system_prompt(str(self.root), now=fixed, read_only=True)
        self.assertIn("read-only mode", prompt)
        self.assertIn("read_file, list_dir, glob, grep", prompt)
        self.assertNotIn("edit_file", prompt)
        self.assertNotIn("run_command", prompt)

    def test_load_prompt_text(self):
        pf = self.root / "prompt.md"
        pf.write_text("Review @foo.py for edge cases.\n")
        fake_tty = type("T", (), {"isatty": lambda self: True})()

        with patch("zz.cli.sys.stdin", fake_tty):
            self.assertIsNone(_load_prompt_text(None, None))
            self.assertEqual(_load_prompt_text(None, str(pf)), "Review @foo.py for edge cases.")
            self.assertEqual(
                _load_prompt_text("Focus on locking.", str(pf)),
                "Focus on locking.\n\nReview @foo.py for edge cases.",
            )
            with self.assertRaises(ValueError):
                _load_prompt_text(None, str(self.root / "missing.md"))

        fake_stdin = StringIO("from stdin\n")
        fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
        with patch("zz.cli.sys.stdin", fake_stdin):
            self.assertEqual(_load_prompt_text(None, "-"), "from stdin")

    def test_batch_mode_out_file(self):
        pf = self.root / "prompt.md"
        pf.write_text("Summarize this repo.\n")
        out_file = self.root / "nested" / "answer.md"
        fake_tty = type("T", (), {"isatty": lambda self: True})()

        class FakeLLM:
            def __init__(self, *_a, **_kw):
                pass
            def context_chars(self, share=1):
                return 32000
            def close(self):
                pass

        class FakeRunner:
            def __init__(self, *_a, **_kw):
                pass
            def run_turn(self, *_a, **_kw):
                return {"content": "Final answer.", "usage": {}, "seconds": 0.1, "streamed": False}

        buf = StringIO()
        with patch("zz.cli.sys.stdin", fake_tty), \
             patch("zz.cli.sys.stdout", buf), \
             patch("zz.cli.LLM", FakeLLM), \
             patch("zz.cli.AgentTurnRunner", FakeRunner), \
             patch("zz.session.sessions_dir", return_value=self.root / "sessions"):
            rc = main(["--prompt-file", str(pf), "--read-only", "-o", str(out_file)])
        self.assertEqual(rc, 0)
        self.assertEqual(out_file.read_text(), "Final answer.")
        self.assertIn("Final answer.", buf.getvalue())

if __name__ == "__main__":
    unittest.main()
