"""Build and verify a clean, secret-free submission ZIP archive."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT = REPO_ROOT / "Twiggy-Genie-Submission.zip"

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    ".next",
    "out",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".hypothesis",
    ".uv-cache",
    "docs",
    "playwright-report",
    "test-results",
}
EXCLUDED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".pyd",
    ".pem",
    ".key",
    ".crt",
    ".cer",
    ".p12",
    ".pfx",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".log",
    ".tsbuildinfo",
    ".tmp",
    ".temp",
    ".bak",
    ".swp",
    ".swo",
    ".orig",
}
EXCLUDED_FILENAMES = {".DS_Store", "Thumbs.db", ".coverage", "coverage.xml"}
SECRET_PATTERNS = (
    ("groq_key", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    (
        "db_credentials",
        re.compile(
            r"postgresql(?:\+asyncpg)?://(?!(?:USER:PASSWORD@HOST|postgres:postgres@(?:localhost|db):5432))"
            r"[^\s:@]+:[^\s@]+@(?!db\.example\.com\b)"
        ),
    ),
)
REQUIRED_FILES = (
    "README.md",
    "ARCHITECTURE.md",
    ".gitignore",
    ".dockerignore",
    "apps/api/.env.example",
    "apps/web/.env.example",
    "apps/api/uv.lock",
    "apps/web/package-lock.json",
    "twiggy_genie_v1/restaurants.csv",
    "twiggy_genie_v1/dishes.csv",
    "apps/api/migrations/env.py",
    "evals/results/2026-12-22.json",
)


def is_excluded(rel_path: Path) -> bool:
    """Return True if a repository-relative path must never be packaged."""
    parts = rel_path.parts
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    name = rel_path.name
    if name in EXCLUDED_FILENAMES:
        return True
    if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
        return True
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    posix = rel_path.as_posix()
    if posix == DEFAULT_OUT.name:
        return True
    if posix.startswith("evals/results/") and posix.endswith("-mock.json"):
        return True
    return False


def collect_files(root: Path) -> list[Path]:
    """Collect approved source files under root."""
    rel_paths: list[Path] = []
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(root), "ls-files", "-z",
                "--cached", "--others", "--exclude-standard",
            ],
            capture_output=True,
            check=True,
        )
        for raw in proc.stdout.decode("utf-8", errors="strict").split("\0"):
            if raw:
                p = Path(raw)
                if not is_excluded(p) and (root / p).is_file():
                    rel_paths.append(p)
    except (OSError, subprocess.SubprocessError):
        for p in root.rglob("*"):
            if p.is_file():
                rel = p.relative_to(root)
                if not is_excluded(rel):
                    rel_paths.append(rel)
    return sorted(dict.fromkeys(rel_paths), key=lambda p: p.as_posix())


def scan_for_secrets(root: Path, rel_paths: list[Path]) -> list[str]:
    """Return redacted findings (<path>:<kind>) if any secret pattern matches."""
    findings: list[str] = []
    for rel in rel_paths:
        data = (root / rel).read_bytes()
        if b"\x00" in data:
            continue
        text = data.decode("utf-8", errors="ignore")
        for kind, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                findings.append(f"{rel.as_posix()}:{kind}")
    return findings


def verify_archive(zip_path: Path) -> dict[str, object]:
    """Extract zip_path to a temporary directory and verify contents and exclusions."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            zf.extractall(tmp_root)

        extracted_rels = [Path(n) for n in names if not n.endswith("/")]
        missing = [req for req in REQUIRED_FILES if not (tmp_root / req).is_file()]
        forbidden = [rel.as_posix() for rel in extracted_rels if is_excluded(rel)]
        secret_hits = scan_for_secrets(tmp_root, extracted_rels)

        if missing or forbidden or secret_hits:
            raise RuntimeError(
                "Archive verification failed: "
                f"missing={missing}, forbidden={forbidden}, secrets={secret_hits}"
            )

        top_folders = sorted({rel.parts[0] for rel in extracted_rels if len(rel.parts) > 1})
        return {
            "files": len(extracted_rels),
            "size_bytes": zip_path.stat().st_size,
            "top_folders": top_folders,
        }


def build_release(output_path: Path) -> dict[str, object]:
    """Package approved files into output_path and verify the extracted archive."""
    files = collect_files(REPO_ROOT)
    pre_hits = scan_for_secrets(REPO_ROOT, files)
    if pre_hits:
        raise RuntimeError(f"Aborted: secret pattern found in staged release files: {pre_hits}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in files:
            zf.write(REPO_ROOT / rel, arcname=rel.as_posix())

    return verify_archive(output_path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    summary = build_release(args.output.resolve())
    size_mb = float(summary["size_bytes"]) / (1024 * 1024)  # type: ignore[arg-type]
    print(f"Created: {args.output.resolve()}")
    print(f"Size: {summary['size_bytes']} bytes ({size_mb:.2f} MB)")
    print(f"Files: {summary['files']}")
    print(f"Top-level folders: {', '.join(summary['top_folders'])}")  # type: ignore[arg-type]
    print("Verified: required files present, excluded sensitive files absent, 0 secrets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
