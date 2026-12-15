import tempfile
import unittest
from pathlib import Path

from zz.context import (
    discover_skills,
    format_context_block,
    load_instructions,
    parse_skill_frontmatter,
    should_auto_compact,
)


class TestContext(unittest.TestCase):
    def test_load_instructions_hierarchy_and_cap(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            gdir = base / "global"
            gdir.mkdir()
            (gdir / "AGENTS.md").write_text("Global rule")

            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "GEMINI.md").write_text("Repo gemini rule")
            sub = repo / "sub"
            sub.mkdir()
            (sub / "AGENTS.md").write_text("Subdir rule")

            loaded = load_instructions(sub, global_dir=gdir)
            texts = [t for _, t in loaded]
            self.assertEqual(texts, ["Global rule", "Repo gemini rule", "Subdir rule"])

            # Size cap truncates cleanly
            (sub / "GEMINI.md").write_text("X" * 5000)
            capped = load_instructions(sub, global_dir=gdir, max_chars=400)
            self.assertTrue(any("truncated" in t for _, t in capped))

    def test_discover_skills_and_override(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            gdir = base / "global"
            (gdir / "skills" / "alpha").mkdir(parents=True)
            (gdir / "skills" / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: >-\n  Global alpha skill\n  line two.\n---\nBody"
            )
            (gdir / "skills" / "beta").mkdir(parents=True)
            (gdir / "skills" / "beta" / "SKILL.md").write_text(
                '---\nname: beta\ndescription: "Global beta"\n---\nBody'
            )

            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / ".agents" / "skills" / "alpha").mkdir(parents=True)
            (repo / ".agents" / "skills" / "alpha" / "SKILL.md").write_text(
                "---\nname: alpha\ndescription: Workspace alpha override\n---\nBody"
            )

            skills = {s["name"]: s for s in discover_skills(repo, global_dir=gdir)}
            self.assertEqual(skills["alpha"]["description"], "Workspace alpha override")
            self.assertEqual(skills["beta"]["description"], "Global beta")

            block = format_context_block(repo, global_dir=gdir)
            self.assertIn("Available Skills", block)
            self.assertIn("Workspace alpha override", block)

    def test_parse_frontmatter_and_auto_compact(self):
        name, desc = parse_skill_frontmatter("no frontmatter")
        self.assertEqual((name, desc), ("", ""))
        self.assertFalse(should_auto_compact(50000, 100000, 10))
        self.assertFalse(should_auto_compact(90000, 100000, 4))
        self.assertTrue(should_auto_compact(90000, 100000, 6))


if __name__ == "__main__":
    unittest.main()
