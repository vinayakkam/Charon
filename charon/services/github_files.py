"""Which repository files are worth indexing. Pure rules over (path, size)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

FileKind = Literal["github_readme", "github_doc", "github_file"]

SKIP_DIRS = {
    "node_modules", "dist", "build", "out", ".next", ".nuxt", ".svelte-kit", "vendor",
    "coverage", "__pycache__", ".venv", "venv", "env", ".git", ".github", ".idea", ".vscode",
    "target", "bin", "obj", "public", "static", "assets", "migrations",
}  # fmt: skip
LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "poetry.lock", "uv.lock",
    "Cargo.lock", "composer.lock", "Gemfile.lock", "go.sum", "Pipfile.lock",
}  # fmt: skip
DOC_EXTENSIONS = {".md", ".mdx", ".rst", ".txt"}
CONFIG_NAMES = {
    "package.json", "pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.py",
    "setup.cfg", "Dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yaml",
    "Makefile", "tsconfig.json", "next.config.js", "next.config.mjs", "next.config.ts",
    "vite.config.ts", "vite.config.js", ".env.example", "go.mod", "Cargo.toml", "pom.xml",
    "build.gradle", "vercel.json", "netlify.toml", "prisma/schema.prisma",
}  # fmt: skip
CODE_EXTENSIONS = {
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs", ".java", ".kt", ".c", ".cpp",
    ".h", ".cs", ".php", ".rb", ".swift", ".dart", ".vue", ".svelte", ".sql", ".sh", ".prisma",
}  # fmt: skip


@dataclass(frozen=True)
class SelectedFile:
    path: str
    sha: str
    kind: FileKind
    strategy: Literal["prose", "code"]
    priority: int  # lower first: readme, docs, config, code


def classify(path: str, size: int, *, max_bytes: int, index_code: bool) -> SelectedFile | None:
    """Returns how to index a file, or None to skip it. `sha` is filled by the caller."""
    pure = PurePosixPath(path)
    parts = pure.parts
    if any(part in SKIP_DIRS for part in parts[:-1]):
        return None
    name = pure.name
    if name in LOCKFILES or name.endswith((".min.js", ".min.css", ".map")):
        return None
    if size > max_bytes or size == 0:
        return None

    suffix = pure.suffix.lower()
    if len(parts) == 1 and name.lower().startswith("readme"):
        return SelectedFile(path, "", "github_readme", "prose", 0)
    if suffix in DOC_EXTENSIONS and (
        suffix != ".txt" or (len(parts) > 1 and parts[0].lower() in {"docs", "doc"})
    ):
        if suffix == ".txt" and name.startswith("requirements"):
            return SelectedFile(path, "", "github_file", "code", 2)
        return SelectedFile(path, "", "github_doc", "prose", 1)
    if name in CONFIG_NAMES or path in CONFIG_NAMES:
        return SelectedFile(path, "", "github_file", "code", 2)
    if index_code and suffix in CODE_EXTENSIONS:
        return SelectedFile(path, "", "github_file", "code", 3)
    return None


def select_files(
    tree: list[dict[str, object]], *, max_files: int, max_bytes: int, index_code: bool
) -> list[SelectedFile]:
    """Pick files from a git tree listing: readme and docs first, then config, then code
    (shallow paths first), capped at `max_files`."""
    picked: list[SelectedFile] = []
    for entry in tree:
        if entry.get("type") != "blob":
            continue
        path, sha = str(entry.get("path", "")), str(entry.get("sha", ""))
        size = int(entry.get("size", 0) or 0)  # type: ignore[call-overload]
        selected = classify(path, size, max_bytes=max_bytes, index_code=index_code)
        if selected:
            picked.append(
                SelectedFile(path, sha, selected.kind, selected.strategy, selected.priority)
            )
    picked.sort(key=lambda f: (f.priority, f.path.count("/"), f.path))
    return picked[:max_files]
