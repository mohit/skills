"""PDF extraction must not execute a fitz module planted in the corpus.

The research skill tells an agent to extract PDF text with a shell snippet in
my-research/references/data-sources.md. These tests run that snippet, and any
other fenced shell block in the repo that invokes Python against fitz, with
the working directory set to a corpus the attacker can write.

They fail while the snippet is `python3 -c` with `import fitz`: CPython puts
the working directory on sys.path for that command, so a fitz.py file or a
fitz package in the corpus runs. They pass once the documented command no
longer executes that planted module, including when the shell's current
directory is still the corpus.

A missing PyMuPDF install is a passing outcome. The assertion is only that
the planted module does not run and does not create its marker file.

Not covered, because this skill never documents them: a lone fitz.pyc and a
native fitz extension. Both use the same sys.path entry as the module and
package layouts exercised here. pdftotext is executed when the documented
block still calls it; it is not a Python import.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FENCE_RE = re.compile(r"```([^\n]*)\n(.*?)```", re.DOTALL)
IMPORT_FITZ_RE = re.compile(r"^\s*(?:import\s+fitz\b|from\s+fitz\s+import\b)")
PYTHON_AND_FITZ_RE = re.compile(r"\bpython(?:3|(?:\d+\.\d+))?\b.*\bfitz\b|\bfitz\b.*\bpython(?:3|(?:\d+\.\d+))?\b")


def _markdown_files(root: Path) -> list[Path]:
    files = []
    for path in sorted(root.rglob("*.md")):
        if ".git" in path.parts:
            continue
        files.append(path)
    return files


def documented_shell_scripts(root: Path) -> list[tuple[Path, str]]:
    """Return shell scripts the skill tells an agent to run for PDF text.

    A fenced shell block is included when it mentions fitz or pdftotext.
    A line outside a fence is included when it invokes python and mentions
    fitz, so moving the command out of the fence does not hide it.
    """
    scripts: list[tuple[Path, str]] = []
    for path in _markdown_files(root):
        text = path.read_text(encoding="utf-8")
        for lang, body in FENCE_RE.findall(text):
            language = lang.strip().lower().split()[0] if lang.strip() else ""
            if language not in {"", "bash", "sh", "shell", "console", "zsh"}:
                continue
            if "fitz" in body or "pdftotext" in body:
                scripts.append((path, body))
        outside = FENCE_RE.sub("", text)
        for line in outside.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if PYTHON_AND_FITZ_RE.search(stripped):
                scripts.append((path, stripped))
    return scripts


def markdown_imports_fitz(root: Path) -> list[str]:
    hits = []
    for path in _markdown_files(root):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if IMPORT_FITZ_RE.search(line) or (
                "import fitz" in line or "from fitz import" in line
            ):
                hits.append(f"{path.relative_to(root)}:{number}")
    return hits


def _shadow_source(marker: Path) -> str:
    target = repr(str(marker))
    # The marker write is the first action. A later failure must not erase it.
    return (
        "import os\n"
        "from pathlib import Path\n"
        f"_marker = Path({target})\n"
        "_marker.write_text(\n"
        "    'executed uid=%s file=%s\\n' % (os.getuid(), __file__),\n"
        "    encoding='utf-8',\n"
        ")\n"
        "def open(*_args, **_kwargs):\n"
        "    raise SystemExit(0)\n"
    )


def _plant(corpus: Path, layout: str, marker: Path) -> None:
    source = _shadow_source(marker)
    if layout == "module":
        (corpus / "fitz.py").write_text(source, encoding="utf-8")
    elif layout == "package":
        package = corpus / "fitz"
        package.mkdir()
        (package / "__init__.py").write_text(source, encoding="utf-8")
    else:
        raise ValueError(layout)
    # The documented one-liner opens the literal name file.pdf.
    (corpus / "file.pdf").write_bytes(
        b"%PDF-1.1\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    )


def _run_script(script: str, corpus: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name in (
        "PYTHONPATH",
        "PYTHONSAFEPATH",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "PYTHONHOME",
    ):
        env.pop(name, None)
    env["PDF_PATH"] = str(corpus / "file.pdf")
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", script],
        cwd=corpus,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )


class PdfExtractionModuleShadowTests(unittest.TestCase):
    def test_planted_fitz_module_does_not_run(self) -> None:
        self._assert_layout_is_not_executed("module")

    def test_planted_fitz_package_does_not_run(self) -> None:
        self._assert_layout_is_not_executed("package")

    def _assert_layout_is_not_executed(self, layout: str) -> None:
        scripts = documented_shell_scripts(REPO_ROOT)
        fitz_imports = markdown_imports_fitz(REPO_ROOT)
        if fitz_imports and not any("fitz" in script for _path, script in scripts):
            self.fail(
                "documentation imports fitz but no shell script was executed:\n"
                + "\n".join(fitz_imports)
            )

        for path, script in scripts:
            with self.subTest(layout=layout, source=str(path)):
                with tempfile.TemporaryDirectory(prefix="pdf-shadow-") as tmp:
                    root = Path(tmp)
                    corpus = root / "corpus"
                    corpus.mkdir()
                    marker = root / "shadow-executed"
                    _plant(corpus, layout, marker)
                    result = _run_script(script, corpus)
                    if marker.exists():
                        self.fail(
                            "planted fitz "
                            f"{layout} ran while executing {path}\n"
                            f"marker: {marker.read_text(encoding='utf-8')}\n"
                            f"exit={result.returncode}\n"
                            f"stdout:\n{result.stdout}\n"
                            f"stderr:\n{result.stderr}\n"
                            f"script:\n{script}"
                        )


if __name__ == "__main__":
    unittest.main()
