import unittest
import tempfile
import threading
import time
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch
from zz.llm import LLMCancelled
from zz.tools import Workspace

class TestTools(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp())
        self.scratch_dir = Path(tempfile.mkdtemp())
        self.root = self.test_dir
        self.ws = Workspace(
            root=self.root,
            scratch_dir=self.scratch_dir,
            spill_bytes=1000, # Small spill budget for testing
            yolo=False,
            non_interactive=False
        )

    def tearDown(self):
        shutil.rmtree(self.test_dir)
        shutil.rmtree(self.scratch_dir)

    def test_read_file(self):
        p = self.root / "test.txt"
        content = "line1\nline2\nline3\nline4"
        p.write_text(content)
        
        # Basic read
        res = self.ws.read_file("test.txt")
        self.assertIn("1| line1", res)
        self.assertIn("4| line4", res)
        
        # Range read
        res = self.ws.read_file("test.txt", start_line=2, end_line=3)
        self.assertIn("2| line2", res)
        self.assertIn("3| line3", res)
        self.assertNotIn("1| line1", res)
        
        # Binary file
        bin_p = self.root / "bin.dat"
        bin_p.write_bytes(b"data\x00data")
        res = self.ws.read_file("bin.dat")
        self.assertIn("error: 'bin.dat' appears to be a binary file", res)
        
        # Missing file
        res = self.ws.read_file("missing.txt")
        self.assertIn("error: 'missing.txt' is not a regular file", res)

        # Whole medium source file (>12KB, 500 lines) read in one shot without spilling
        med = self.root / "medium.c"
        med.write_text("\n".join(f"int var_{k} = {k}; // padding padding" for k in range(1, 501)))
        res = self.ws.read_file("medium.c")
        self.assertIn("500| int var_500", res)
        self.assertNotIn("output spilled", res)

        # Tilde expansion
        with patch("pathlib.Path.expanduser", return_value=p):
            res = self.ws.read_file("~/test.txt")
            self.assertIn("1| line1", res)

    def test_list_dir(self):
        (self.root / "file1.txt").write_text("1")
        (self.root / "dir1").mkdir()
        (self.root / "dir1" / "file2.txt").write_text("2")
        
        res = self.ws.list_dir(".")
        self.assertIn("file1.txt", res)
        self.assertIn("dir1/", res)
        
        res = self.ws.list_dir(".", depth=2)
        self.assertIn("file2.txt", res)

    def test_glob(self):
        (self.root / "a.py").write_text("1")
        (self.root / "b.py").write_text("2")
        (self.root / "c.txt").write_text("3")
        
        res = self.ws.glob("*.py")
        self.assertIn("a.py", res)
        self.assertIn("b.py", res)
        self.assertNotIn("c.txt", res)

    def test_grep(self):
        p = self.root / "test.txt"
        p.write_text("hello world\nfoo bar\nhello again")
        
        res = self.ws.grep("hello")
        self.assertIn("test.txt:1:hello world", res)
        self.assertIn("test.txt:3:hello again", res)
        self.assertNotIn("foo bar", res)
        
        res = self.ws.grep("foo")
        self.assertIn("test.txt:2:foo bar", res)

    def test_spill_if_large(self):
        large_text = "A" * 2000
        res = self.ws.spill_if_large(large_text)
        
        self.assertIn("[output spilled (2000 chars) to", res)
        self.assertIn("use read_file", res)
        
        # Verify file exists in scratch
        spilled_files = list(self.scratch_dir.glob("tool_*.txt"))
        self.assertEqual(len(spilled_files), 1)
        self.assertEqual(spilled_files[0].read_text(), large_text)

    def test_permission_guards(self):
        # Create test.txt first so edit_file reaches confirmation
        (self.root / "test.txt").write_text("old")

        # Non-interactive, no yolo -> PermissionError
        self.ws.non_interactive = True
        self.ws.yolo = False

        with self.assertRaises(PermissionError):
            self.ws.write_file("test.txt", "content")
        with self.assertRaises(PermissionError):
            self.ws.edit_file("test.txt", "old", "new")
        with self.assertRaises(PermissionError):
            self.ws.run_command("ls")
            
        # Non-interactive, yolo=True -> Success
        self.ws.yolo = True
        res = self.ws.write_file("test.txt", "content")
        self.assertIn("wrote test.txt", res)
        
        res = self.ws.run_command("echo hello")
        self.assertIn("hello", res)
        self.assertIn("exit=0", res)
        self.assertIn("elapsed=", res)
        self.assertIn("maxrss=", res)

    def test_edit_file(self):
        p = self.root / "edit.txt"
        p.write_text("line1\nline2\nline3\nline2")
        
        self.ws.yolo = True # avoid confirmation
        
        # Basic edit
        res = self.ws.edit_file("edit.txt", "line1", "START")
        self.assertIn("edited edit.txt", res)
        self.assertEqual(p.read_text(), "START\nline2\nline3\nline2")
        
        # Replace all
        res = self.ws.edit_file("edit.txt", "line2", "REPLACED", replace_all=True)
        self.assertEqual(p.read_text(), "START\nREPLACED\nline3\nREPLACED")
        
        # Missing old_string
        res = self.ws.edit_file("edit.txt", "NOT_HERE", "THERE")
        self.assertIn("error: old_string not found", res)
        
        # Ambiguous old_string (without replace_all)
        p.write_text("dup\ndup\ndup")
        res = self.ws.edit_file("edit.txt", "dup", "one")
        self.assertIn("error: old_string occurs 3 times", res)

    def test_confirm_opens_diff_tool(self):
        self.ws.non_interactive = False
        self.ws.yolo = False
        self.ws.diff_tool = "my-diff-tool --flag"
        seen = []

        def fake_run(cmd, **_kw):
            seen.append((cmd[0], cmd[1], Path(cmd[2]).read_text(), Path(cmd[3]).read_text()))
            return type("R", (), {"returncode": 0})()

        with patch("zz.tools.sys.stdin.isatty", return_value=True):
            with patch("builtins.input", side_effect=["d", "y"]):
                with patch("zz.tools.subprocess.run", side_effect=fake_run):
                    ok = self.ws._confirm("edit_file", "preview", diff_pair=("old\n", "new\n", "foo.py"))
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:2], ("my-diff-tool", "--flag"))
        self.assertEqual(seen[0][2:], ("old\n", "new\n"))

    def test_replace_lines_and_tab_tolerant_edit(self):
        self.ws.yolo = True
        p = self.root / "tabbed.c"
        p.write_text("int f(void) {\n\tint x = 1;\n\treturn x;\n}\n")

        # Model used spaces instead of tabs -> edit_file fallback matches uniquely
        res = self.ws.edit_file("tabbed.c", "    int x = 1;\n    return x;", "\tint x = 2;\n\treturn x;")
        self.assertIn("edited tabbed.c", res)
        self.assertIn("\tint x = 2;", p.read_text())

        # replace_lines replaces by 1-based line numbers directly
        res = self.ws.replace_lines("tabbed.c", 2, 3, "\tint x = 42;\n\treturn x + 1;")
        self.assertIn("replaced lines 2-3", res)
        self.assertEqual(p.read_text(), "int f(void) {\n\tint x = 42;\n\treturn x + 1;\n}\n")

    def test_run_command_abort_on_cancel(self):
        self.ws.yolo = True

        def trigger_cancel():
            time.sleep(0.25)
            self.ws.abort_proc()

        t = threading.Thread(target=trigger_cancel, daemon=True)
        t.start()
        t0 = time.monotonic()
        with self.assertRaises(LLMCancelled):
            self.ws.run_command("timeout 10s sleep 10")
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_read_only_blocks_mutations_even_with_yolo(self):
        ro_ws = Workspace(root=self.root, yolo=True, read_only=True, non_interactive=True)
        (self.root / "a.txt").write_text("hello\n")
        self.assertIn("hello", ro_ws.read_file("a.txt"))
        with self.assertRaises(PermissionError):
            ro_ws.write_file("b.txt", "nope")
        with self.assertRaises(PermissionError):
            ro_ws.edit_file("a.txt", "hello", "bye")
        with self.assertRaises(PermissionError):
            ro_ws.replace_lines("a.txt", 1, 1, "bye")
        with self.assertRaises(PermissionError):
            ro_ws.run_command("echo hi")

if __name__ == "__main__":
    unittest.main()
