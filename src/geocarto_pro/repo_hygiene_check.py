"""Repository hygiene checker for GeoCarto-Pro.

Scans tracked source files for accidental credential leaks, hardcoded personal
machine paths, oversized binary blobs, and missing repository metadata.
Uses only Python standard library modules so it runs identically in GitHub CI
and local ArcGIS Pro Python environments.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

from ._paths import find_repo_root

REPO_ROOT = find_repo_root(Path(__file__).resolve()) or Path.cwd().resolve()

SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "bin",
    "obj",
    "dist",
    "artifacts",
    "evidence",
    ".venv",
    "venv",
}

BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".esriaddinx",
    ".dll",
    ".exe",
    ".tif",
    ".tiff",
    ".shp",
    ".dbf",
    ".shx",
    ".gpkg",
    ".aprx",
    ".pagx",
    ".lyrx",
}

MAX_BINARY_BYTES = 10 * 1024 * 1024  # 10 MB

REQUIRED_FILES = ("LICENSE", "README.md", "pyproject.toml", "AGENT_SKILL.md")

# Files that legitimately contain regex fixtures, path-pattern tests, or local-only gitignored notes.
SELF_TEST_EXEMPT = {
    "src/geocarto_pro/repo_hygiene_check.py",
    "scripts/repo_hygiene_check.py",
    "tests/test_repo_hygiene.py",
    "tests/test_addin_build.py",
    "LOCAL_CONTEXT.md",
}

PERSONAL_PATH_PATTERNS = {
    "windows_user_profile": re.compile(r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)[^\\\s/'\"]+", re.I),
    "unix_home_dir": re.compile(r"(?:/Users/|/home/)[A-Za-z0-9._-]+"),
    "personal_desktop_path": re.compile(r"[A-Za-z]:(?:\\{1,2}|/)(?:桌面|文档|Desktop)(?:\\{1,2}|/)", re.I),
}

SECRET_PATTERNS = {
    "private_key_block": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "github_pat": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),
    "hardcoded_bridge_token": re.compile(
        r"GEOCARTO_BRIDGE_TOKEN['\"\s:=]+[A-Za-z0-9_\-]{24,}"
    ),
    "bearer_secret": re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{32,}\b"),
}


def _iter_repo_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            files.append(Path(dirpath) / name)
    return files


def audit_repository(
    root: Path | str = REPO_ROOT,
    max_binary_bytes: int = MAX_BINARY_BYTES,
) -> Dict[str, Any]:
    """Audit a GeoCarto-Pro working tree for security and hygiene issues.

    Parameters
    ----------
    root:
        Repository root directory to scan.
    max_binary_bytes:
        Maximum allowed size in bytes for any single binary file.

    Returns
    -------
    dict
        Report containing ``passed`` (bool), ``scanned_files`` (int), and
        ``issues`` (list of structured issue dictionaries).
    """
    repo = Path(root).resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo}")
    if max_binary_bytes <= 0:
        raise ValueError("max_binary_bytes must be a positive integer")

    issues: List[Dict[str, Any]] = []

    for req in REQUIRED_FILES:
        if not (repo / req).is_file():
            issues.append(
                {
                    "kind": "missing_required_file",
                    "path": req,
                    "detail": f"Required repository file missing: {req}",
                }
            )

    files = _iter_repo_files(repo)
    for path in files:
        rel = path.relative_to(repo).as_posix()
        suffix = path.suffix.lower()

        if suffix in BINARY_SUFFIXES:
            size = path.stat().st_size
            if size > max_binary_bytes:
                issues.append(
                    {
                        "kind": "oversized_binary",
                        "path": rel,
                        "detail": f"Binary file size {size} exceeds limit {max_binary_bytes} bytes",
                    }
                )
            continue

        if rel in SELF_TEST_EXEMPT:
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for lineno, line in enumerate(text.splitlines(), start=1):
            for name, pattern in PERSONAL_PATH_PATTERNS.items():
                if pattern.search(line):
                    issues.append(
                        {
                            "kind": f"personal_path:{name}",
                            "path": rel,
                            "line": lineno,
                            "detail": f"Personal machine path matched ({name})",
                        }
                    )
            for name, pattern in SECRET_PATTERNS.items():
                if pattern.search(line):
                    issues.append(
                        {
                            "kind": f"secret:{name}",
                            "path": rel,
                            "line": lineno,
                            "detail": f"Potential secret token matched ({name})",
                        }
                    )

    return {
        "passed": len(issues) == 0,
        "root": str(repo),
        "scanned_files": len(files),
        "issues": issues,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run GeoCarto-Pro repository hygiene and secret-leak checks."
    )
    parser.add_argument(
        "--root",
        default=str(REPO_ROOT),
        help="Repository root directory to audit (default: current repo).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full report as JSON.",
    )
    args = parser.parse_args(argv)

    report = audit_repository(Path(args.root))
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(
            f"HYGIENE {status}: scanned={report['scanned_files']} "
            f"issues={len(report['issues'])}"
        )
        for item in report["issues"]:
            loc = f"{item['path']}:{item['line']}" if "line" in item else item["path"]
            print(f"  - [{item['kind']}] {loc} — {item['detail']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
