import tempfile
import unittest
from pathlib import Path

from zz.review import (
    extract_json,
    normalize_findings,
    render_findings,
    render_search,
    split_diff,
    verify_evidence,
    verify_search_candidates,
)
from zz.tools import Workspace


class TestReview(unittest.TestCase):
    def test_extract_json_and_normalize(self):
        raw = '<think>hmm</think>\n```json\n[{"severity":"critical","file":"a.c","line":"12","title":"bug","confidence":90}]\n```'
        arr = extract_json(raw, list)
        self.assertIsNotNone(arr)
        norm = normalize_findings(arr)
        self.assertEqual(len(norm), 1)
        self.assertEqual(norm[0]["severity"], "blocker")
        self.assertEqual(norm[0]["line"], 12)
        self.assertAlmostEqual(norm[0]["confidence"], 0.9)

    def test_verify_evidence_and_render(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "foo.c").write_text("int a = 1;\nint b = 2;\nreturn a + b;\n")
            ws = Workspace(root=root, yolo=True, non_interactive=True)
            findings = [
                {
                    "severity": "major",
                    "file": "foo.c",
                    "line": 3,
                    "title": "real quote",
                    "detail": "detail",
                    "evidence": "return a + b;",
                    "confidence": 0.9,
                    "votes": 1,
                    "lenses": ["correctness"],
                },
                {
                    "severity": "minor",
                    "file": "foo.c",
                    "line": 1,
                    "title": "fake quote",
                    "detail": "detail",
                    "evidence": "nonexistent_symbol_xyz();",
                    "confidence": 0.8,
                    "votes": 1,
                    "lenses": ["correctness"],
                },
            ]
            verify_evidence(findings, ws)
            self.assertTrue(findings[0]["verified_quote"])
            self.assertFalse(findings[1]["verified_quote"])
            md = render_findings(findings, [{"lens": "correctness", "pass": 1, "chunk": 1, "status": "ok", "n": 2}])
            self.assertIn("real quote", md)
            self.assertIn("[UNVERIFIED QUOTE]", md)

    def test_verify_search_candidates_and_split_diff(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ops.c").write_text("static int my_open(void) {\n    return 0;\n}\n")
            ws = Workspace(root=root, yolo=True, non_interactive=True)
            cands = [{"file": "ops.c", "start_line": 1, "end_line": 3, "symbol": "my_open", "why": "target"}]
            verify_search_candidates(cands, ws)
            self.assertTrue(cands[0]["verified"])
            md = render_search({"summary": "found it", "candidates": cands}, "my_open", ws, show_code=True)
            self.assertIn("my_open", md)
            self.assertIn("return 0;", md)

        diff = "diff --git a/a.c b/a.c\n@@ -1 +1 @@\n-x\n+y\n" * 4
        chunks = split_diff(diff, 60)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), diff)


if __name__ == "__main__":
    unittest.main()
