import unittest
import json
import tempfile
import shutil
from pathlib import Path
from zz.session import Session, list_sessions, find_session, sanitize_messages

class TestSession(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path(tempfile.mkdtemp())
        self.cwd = str(self.test_dir)
        self.model = "test-model"

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_create(self):
        sess = Session.create(cwd=self.cwd, model=self.model, label="test-label", base_dir=self.test_dir)
        self.assertIn("test-label", sess.session_id)
        self.assertTrue(sess.jsonl_path.exists())
        
        # Check header
        lines = sess.jsonl_path.read_text().splitlines()
        header = json.loads(lines[0])
        self.assertEqual(header["kind"], "meta")
        self.assertEqual(header["cwd"], self.cwd)
        self.assertEqual(header["model"], self.model)

    def test_append_event(self):
        sess = Session.create(cwd=self.cwd, model=self.model, base_dir=self.test_dir)
        sess.append_event("message", {"role": "user", "content": "hello"})
        
        lines = sess.jsonl_path.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        event = json.loads(lines[1])
        self.assertEqual(event["kind"], "message")
        self.assertEqual(event["data"]["content"], "hello")

    def test_render_md(self):
        sess = Session.create(cwd=self.cwd, model=self.model, base_dir=self.test_dir)
        sess.messages = [
            {"role": "user", "content": "Hello!"},
            {"role": "assistant", "content": "Hi there!", "tool_calls": [
                {"id": "call_1", "function": {"name": "read_file", "arguments": '{"path": "test.txt"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "file content"},
        ]
        md_path = sess.render_md()
        content = md_path.read_text()
        
        # YAML frontmatter
        self.assertIn(f"id: {sess.session_id}", content)
        self.assertIn(f"cwd: {self.cwd}", content)
        self.assertIn("turns: 1", content)
        
        # Sections
        self.assertIn("## User", content)
        self.assertIn("Hello!", content)
        self.assertIn("## Assistant", content)
        self.assertIn("Hi there!", content)
        self.assertIn("<summary>Tool call: <code>read_file</code></summary>", content)
        self.assertIn("<summary>Tool result (call_1)</summary>", content)
        self.assertIn("file content", content)

    def test_load_roundtrip(self):
        sess = Session.create(cwd=self.cwd, model=self.model, base_dir=self.test_dir)
        sess.messages = [{"role": "user", "content": "roundtrip"}]
        sess.append_event("message", sess.messages[0])
        sess.record_always_allow("read_file")
        
        loaded_sess, dropped = Session.load(sess.jsonl_path)
        self.assertEqual(dropped, 0)
        self.assertEqual(loaded_sess.session_id, sess.session_id)
        self.assertEqual(loaded_sess.messages, sess.messages)
        self.assertIn("read_file", loaded_sess.always_allowed)

    def test_crash_recovery(self):
        sess = Session.create(cwd=self.cwd, model=self.model, base_dir=self.test_dir)
        sess.append_event("message", {"role": "user", "content": "valid"})
        
        with open(sess.jsonl_path, "a") as f:
            f.write('{"kind": "message", "data": {"role": "user", "content": "truncated')
            
        loaded_sess, dropped = Session.load(sess.jsonl_path)
        self.assertEqual(dropped, 1)
        self.assertEqual(len(loaded_sess.messages), 1)
        self.assertEqual(loaded_sess.messages[0]["content"], "valid")

    def test_dangling_tool_calls(self):
        # Case 1: Assistant has tool_calls, but no tool replies follow
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "calling tool", "tool_calls": [{"id": "1", "function": {"name": "f"}}]},
            {"role": "user", "content": "why no reply?"},
        ]
        cleaned, dropped = sanitize_messages(msgs)
        self.assertEqual(dropped, 1)
        self.assertEqual(len(cleaned), 2)
        self.assertEqual(cleaned[0]["role"], "user")
        self.assertEqual(cleaned[1]["role"], "user")

        # Case 2: Assistant has tool_calls, some tool replies follow, but not all
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}, {"id": "2"}]},
            {"role": "tool", "tool_call_id": "1", "content": "res1"},
        ]
        cleaned, dropped = sanitize_messages(msgs)
        self.assertEqual(dropped, 2) # Assistant + tool reply are dropped if not all IDs are present
        self.assertEqual(len(cleaned), 0)

        # Case 3: All tool replies present
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}, {"id": "2"}]},
            {"role": "tool", "tool_call_id": "1", "content": "res1"},
            {"role": "tool", "tool_call_id": "2", "content": "res2"},
        ]
        cleaned, dropped = sanitize_messages(msgs)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(cleaned), 3)

    def test_list_and_find_sessions(self):
        # Create multiple sessions
        s1 = Session.create(cwd=self.cwd, model=self.model, label="sess1", base_dir=self.test_dir)
        s1.append_event("message", {"role": "user", "content": "first session"})
        
        s2 = Session.create(cwd=self.cwd, model=self.model, label="sess2", base_dir=self.test_dir)
        s2.append_event("message", {"role": "user", "content": "second session"})
        
        # List all
        all_s = list_sessions(base_dir=self.test_dir)
        self.assertEqual(len(all_s), 2)
        
        # Find by ID
        path = find_session(s1.session_id, base_dir=self.test_dir)
        self.assertEqual(path, s1.jsonl_path)
        
        # Find by partial ID
        path = find_session("sess1", base_dir=self.test_dir)
        self.assertEqual(path, s1.jsonl_path)
        
        # Filter by cwd
        other_dir = Path(tempfile.mkdtemp())
        s3 = Session.create(cwd=str(other_dir), model=self.model, label="sess3", base_dir=self.test_dir)
        
        all_s_cwd = list_sessions(cwd=self.cwd, base_dir=self.test_dir)
        self.assertEqual(len(all_s_cwd), 2)
        
        shutil.rmtree(other_dir)

if __name__ == "__main__":
    unittest.main()
