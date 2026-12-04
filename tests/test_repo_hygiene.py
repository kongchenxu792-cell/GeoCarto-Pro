"""Unit tests for scripts/repo_hygiene_check.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import repo_hygiene_check as hygiene  # noqa: E402


def _seed_minimal_repo(tmp: Path) -> None:
    for name in hygiene.REQUIRED_FILES:
        (tmp / name).write_text(f"# {name}\n", encoding="utf-8")


class RepoHygieneTests(unittest.TestCase):
    def test_current_repository_passes_hygiene_check(self):
        report = hygiene.audit_repository(ROOT)
        self.assertTrue(report["passed"], report["issues"])
        self.assertGreater(report["scanned_files"], 30)

    def test_missing_required_file_fails(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "README.md").write_text("# demo\n", encoding="utf-8")
            report = hygiene.audit_repository(tmp)
            self.assertFalse(report["passed"])
            kinds = {item["kind"] for item in report["issues"]}
            self.assertIn("missing_required_file", kinds)

    def test_detects_personal_paths(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _seed_minimal_repo(tmp)
            (tmp / "sample.py").write_text(
                'DATA = r"C:\\Users\\Alice\\Desktop\\dem.tif"\n',
                encoding="utf-8",
            )
            report = hygiene.audit_repository(tmp)
            self.assertFalse(report["passed"])
            kinds = [item["kind"] for item in report["issues"]]
            self.assertTrue(any(k.startswith("personal_path:") for k in kinds), kinds)

    def test_detects_secret_patterns(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _seed_minimal_repo(tmp)
            fake_gh = "ghp_" + "A" * 36
            (tmp / "leak.txt").write_text(f"token={fake_gh}\n", encoding="utf-8")
            report = hygiene.audit_repository(tmp)
            self.assertFalse(report["passed"])
            kinds = [item["kind"] for item in report["issues"]]
            self.assertIn("secret:github_pat", kinds)

    def test_detects_oversized_binary(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _seed_minimal_repo(tmp)
            (tmp / "big.png").write_bytes(b"\x89PNG" + b"\x00" * 1024)
            report = hygiene.audit_repository(tmp, max_binary_bytes=512)
            self.assertFalse(report["passed"])
            self.assertEqual(report["issues"][0]["kind"], "oversized_binary")

    def test_invalid_arguments_raise(self):
        with self.assertRaises(FileNotFoundError):
            hygiene.audit_repository(ROOT / "nonexistent_dir_xyz")
        with self.assertRaises(ValueError):
            hygiene.audit_repository(ROOT, max_binary_bytes=0)


if __name__ == "__main__":
    unittest.main()
