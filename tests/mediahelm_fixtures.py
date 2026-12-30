"""A minimal Mediahelm checkout for the deploy tests (synthetic content only)."""

from pathlib import Path

SOURCE_FILES = {
    "pyproject.toml": "[project]\nname = 'mediahelm'\n",
    "uv.lock": "version = 1\n",
    ".python-version": "3.14\n",
    "README.md": "# Mediahelm\n",
    "LICENSE": "BSD\n",
    "src/mediahelm/__init__.py": "",
    "src/mediahelm/cli.py": "# cli\n",
    "src/mediahelm/worker/run.py": "# run\n",
    "tests/test_cli.py": "# not shipped\n",
}


def make_source(root: Path) -> Path:
    source = root / "mediahelm"
    for name, content in SOURCE_FILES.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return source


def key(name: str) -> str:
    """A key of the shape that ``mediahelm new-key`` makes."""

    return f"fixture-{name}-".replace("_", "-").ljust(43, "0")
