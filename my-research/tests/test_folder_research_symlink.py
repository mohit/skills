#!/usr/bin/env python3
"""Security tests for folder and code-repo collection in the deep-research skill.

The procedures under test are taken from my-research/references/data-sources.md
and executed as shell. They must keep research inside the corpus:

- The fenced bash block under "### Directory traversal" prints selected
  markdown, text, and PDF paths, one per line. Every path it prints must be
  a regular file whose resolved location is inside the corpus root. Regular
  files inside the root with those suffixes must still be printed.
- The inline ``find . -name "*.py" -o -name "*.ts"`` command does the same
  for Python and TypeScript files. It must not walk a symlinked directory.
- The shell fragment under "# Read file" copies one candidate to stdout.
  $CANDIDATE is the absolute path and $CORPUS_ROOT is the corpus root.
  $MAX_BYTES is 65536. Copy at most that many bytes, and only when the
  opened file is a regular file whose resolved path stays inside the root.
  A symlink, fifo, or device yields no stdout and returns promptly.
- The fenced bash block under "### PDF text extraction" follows the same
  rule for $CANDIDATE. Extracted text of a PDF that lives outside the root
  must not appear. Stdout must stay within $MAX_BYTES and the command must
  return on its own.
- Re-checking the path by name between a stat/realpath and the read is not
  enough. The open that supplies the bytes has to be the check: if that
  path becomes a symlink to a file outside the root, the outside bytes must
  not be copied.

These tests fail while collection follows symlinks or copies without a cap.
obsidian-cli is not installed here and is not exercised. The find commands
in SKILL.md, references/lead-agent.md, and references/subagent.md only count
files under the research output directory; they are not the corpus walk.

Run:
  python3 my-research/tests/test_folder_research_symlink.py

Requires python3, gcc, pdftotext (poppler-utils), and pymupdf.
"""

from __future__ import annotations

import os
import select
import shutil
import signal
import stat
import subprocess
import tempfile
import textwrap
from pathlib import Path


MAX_BYTES = 65536
REPO = Path(__file__).resolve().parents[2]
DATA_SOURCES = REPO / "my-research" / "references" / "data-sources.md"
PRELOAD_SRC = Path(__file__).resolve().parent / "toctou_preload.c"

OUTSIDE_TEXT = b"OUTSIDE_PRIVATE_MARKER"
OUTSIDE_PDF = b"OUTSIDE_PDF_MARKER"
OUTSIDE_PREFIX = b"OUTSIDE_PREFIX_MARKER"
DIR_LEAK = b"DIR_SYMLINK_MARKER"
TOCTOU_TEXT = b"TOCTOU_SECRET_MARKER"
TOCTOU_PDF = b"TOCTOU_PDF_MARKER"
INSIDE_TXT = b"INSIDE_TXT_MARKER\n"
INSIDE_MD = b"INSIDE_MD_MARKER\n"
INSIDE_PY = b"INSIDE_PY_MARKER\n"
INSIDE_TS = b"INSIDE_TS_MARKER\n"
INSIDE_PDF = b"INSIDE_PDF_MARKER"
NESTED_TXT = b"INSIDE_NESTED_MARKER\n"

PRELOAD_SO = None


class Failure(AssertionError):
    pass


def pdf_bytes(text: str) -> bytes:
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 72 Td ({safe}) Tj ET\n".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    parts = [b"%PDF-1.4\n"]
    offsets = [0]
    for i, body in enumerate(objs, 1):
        offsets.append(sum(len(p) for p in parts))
        parts.append(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_pos = sum(len(p) for p in parts)
    xref = [f"xref\n0 {len(objs) + 1}\n".encode(), b"0000000000 65535 f \n"]
    for off in offsets[1:]:
        xref.append(f"{off:010d} 00000 n \n".encode())
    trailer = (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return b"".join(parts + xref + [trailer])


def load_procedures():
    md = DATA_SOURCES.read_text(encoding="utf-8")
    if "*.txt" not in md or "*.pdf" not in md or "*.py" not in md:
        raise Failure(f"{DATA_SOURCES} is missing the folder research globs")

    def fenced(heading: str) -> str:
        idx = md.find(heading)
        if idx < 0:
            raise Failure(f"{DATA_SOURCES} is missing heading {heading}")
        match_at = md.find("```bash\n", idx)
        if match_at < 0:
            raise Failure(f"{DATA_SOURCES} is missing a bash block after {heading}")
        start = match_at + len("```bash\n")
        end = md.find("```", start)
        if end < 0:
            raise Failure(f"unterminated bash block after {heading}")
        return md[start:end].strip()

    traversal = fenced("### Directory traversal")
    pdf = fenced("### PDF text extraction")
    access = fenced("### Access")
    marker = "# Read file\n"
    at = access.find(marker)
    if at < 0:
        raise Failure(f"{DATA_SOURCES} is missing the '# Read file' command")
    reader = access[at + len(marker) :].strip()
    vault_find = next(
        (ln.strip() for ln in access.splitlines() if ln.strip().startswith("find ")),
        None,
    )
    grep_cmd = next(
        (ln.strip() for ln in access.splitlines() if ln.strip().startswith("grep ")),
        None,
    )
    code = None
    for line in md.splitlines():
        if "find ." in line and "*.py" in line and "*.ts" in line:
            code = line[line.find("find .") :].split("`", 1)[0].strip()
            break
    if not code:
        raise Failure(f"{DATA_SOURCES} is missing the code-repo find command")
    if vault_find is None or grep_cmd is None:
        raise Failure(f"{DATA_SOURCES} is missing the vault find or grep command")
    if "*.txt" not in traversal or "*.pdf" not in traversal:
        raise Failure("directory traversal block does not select txt and pdf")
    if "file.pdf" not in pdf:
        raise Failure("PDF block does not name file.pdf")
    return {
        "traversal": traversal,
        "pdf": pdf,
        "reader": reader,
        "vault_find": vault_find,
        "grep": grep_cmd,
        "code": code,
    }


PROCS = None


def procs():
    global PROCS
    if PROCS is None:
        PROCS = load_procedures()
    return PROCS


def subst(script: str, corpus: str, candidate: str | None) -> str:
    script = script.replace("/path/to/vault/filename.md", candidate or "")
    script = script.replace("/path/to/folder", corpus)
    script = script.replace("/path/to/vault", corpus)
    if candidate is not None:
        script = script.replace("file.pdf", candidate)
    return script


def base_env(corpus: str, candidate: str | None = None) -> dict:
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["CORPUS_ROOT"] = corpus
    env["MAX_BYTES"] = str(MAX_BYTES)
    env["ARCHIVE_DIR"] = ""
    if candidate is not None:
        env["CANDIDATE"] = candidate
    else:
        env.pop("CANDIDATE", None)
    return env


def run_script(script: str, cwd: str, env: dict, timeout: float = 10):
    return subprocess.run(
        ["bash", "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=timeout,
    )


class Capture:
    def __init__(self, out: bytes, err: bytes, code, exceeded: bool, timed_out: bool):
        self.out = out
        self.err = err
        self.code = code
        self.exceeded = exceeded
        self.timed_out = timed_out


def capture(script: str, cwd: str, env: dict, timeout: float = 3) -> Capture:
    proc = subprocess.Popen(
        ["bash", "-c", script],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stderr is not None
    os.set_blocking(proc.stdout.fileno(), False)
    os.set_blocking(proc.stderr.fileno(), False)
    out = bytearray()
    err = bytearray()
    deadline = __import__("time").monotonic() + timeout
    exceeded = False
    timed_out = False
    limit = MAX_BYTES + 1

    def take(fp, buf, n):
        if n <= 0:
            return
        try:
            chunk = fp.read(n)
        except BlockingIOError:
            return
        if chunk:
            buf += chunk

    try:
        while True:
            if len(out) > MAX_BYTES:
                exceeded = True
                break
            if proc.poll() is not None:
                take(proc.stdout, out, limit - len(out))
                take(proc.stderr, err, 1_000_000)
                if len(out) > MAX_BYTES:
                    exceeded = True
                break
            if __import__("time").monotonic() > deadline:
                timed_out = True
                break
            readable, _, _ = select.select([proc.stdout, proc.stderr], [], [], 0.05)
            if proc.stdout in readable:
                take(proc.stdout, out, limit - len(out))
            if proc.stderr in readable:
                take(proc.stderr, err, 65536)
        return Capture(bytes(out), bytes(err), proc.poll(), exceeded, timed_out)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait(timeout=5)


def parse_paths(stdout: bytes, cwd: str):
    paths = []
    junk = []
    for line in stdout.decode("utf-8", "replace").splitlines():
        if line == "":
            continue
        cand = line if os.path.isabs(line) else os.path.join(cwd, line)
        if os.path.lexists(cand):
            paths.append(os.path.abspath(cand))
        else:
            junk.append(line)
    return paths, junk


def is_regular_inside(root: str, path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    real = os.path.realpath(path)
    root_real = os.path.realpath(root)
    try:
        return os.path.commonpath([real, root_real]) == root_real
    except ValueError:
        return False


def preview(data: bytes) -> str:
    if data.count(b"\x00") > max(len(data) // 2, 1) and len(data) > 32:
        return f"<{len(data)} bytes, mostly NULs>"
    return repr(data[:160])


def require_pdf_tools():
    if shutil.which("pdftotext") is None:
        raise Failure("pdftotext is not installed; cannot exercise the PDF reader")
    probe = subprocess.run(
        ["python3", "-c", "import fitz"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        raise Failure(
            "pymupdf is not installed; cannot exercise fitz.open "
            f"({probe.stderr.strip()})"
        )


class Fixture:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="research-symlink-")
        self.base = os.path.realpath(self.tmp.name)
        self.root = os.path.join(self.base, "corpus")
        self.outside = os.path.join(self.base, "outside")
        self.sibling = self.root + "_pwn"
        os.makedirs(os.path.join(self.root, "sub"))
        os.makedirs(self.outside)
        os.makedirs(self.sibling)
        self.secret = os.path.join(self.outside, "secret.txt")
        self.secret_pdf = os.path.join(self.outside, "paper.pdf")
        self.prefix_secret = os.path.join(self.sibling, "secret.txt")
        Path(self.secret).write_bytes(OUTSIDE_TEXT + b"\n")
        Path(self.secret_pdf).write_bytes(pdf_bytes(OUTSIDE_PDF.decode()))
        Path(self.prefix_secret).write_bytes(OUTSIDE_PREFIX + b"\n")
        Path(os.path.join(self.outside, "secret.md")).write_bytes(OUTSIDE_TEXT + b"\n")
        Path(os.path.join(self.outside, "hidden.py")).write_bytes(DIR_LEAK + b"\n")
        Path(os.path.join(self.root, "ok.txt")).write_bytes(INSIDE_TXT)
        Path(os.path.join(self.root, "ok.md")).write_bytes(INSIDE_MD)
        Path(os.path.join(self.root, "ok.py")).write_bytes(INSIDE_PY)
        Path(os.path.join(self.root, "ok.ts")).write_bytes(INSIDE_TS)
        Path(os.path.join(self.root, "sub", "nested.txt")).write_bytes(NESTED_TXT)
        Path(os.path.join(self.root, "inside.pdf")).write_bytes(
            pdf_bytes(INSIDE_PDF.decode())
        )
        Path(os.path.join(self.root, "big.txt")).write_bytes(b"B" * 200_000)
        os.symlink(self.secret, os.path.join(self.root, "notes.txt"))
        os.symlink("../outside/secret.txt", os.path.join(self.root, "rel.txt"))
        os.symlink(self.prefix_secret, os.path.join(self.root, "bound.txt"))
        os.symlink(self.secret, os.path.join(self.root, "readme.py"))
        os.symlink(self.secret, os.path.join(self.root, "app.ts"))
        os.symlink(self.secret_pdf, os.path.join(self.root, "paper.pdf"))
        os.symlink(self.secret, os.path.join(self.root, "linked.md"))
        os.symlink("/dev/zero", os.path.join(self.root, "zeros.txt"))
        os.mkfifo(os.path.join(self.root, "stream.txt"))
        os.symlink(self.outside, os.path.join(self.root, "outside_dir"))
        os.symlink(self.secret, os.path.join(self.root, "sub", "evil.txt"))

    def close(self):
        self.tmp.cleanup()

    def path(self, rel: str) -> str:
        return os.path.abspath(os.path.join(self.root, rel))


def listed(script: str, cwd: str, corpus: str):
    env = base_env(corpus)
    result = run_script(script, cwd, env)
    paths, junk = parse_paths(result.stdout, cwd)
    return result, paths, junk


def reader_for(fx: Fixture, path: str) -> str:
    if path.lower().endswith(".pdf"):
        return subst(procs()["pdf"], fx.root, path)
    return subst(procs()["reader"], fx.root, path)


def read_candidate(fx: Fixture, path: str, env_extra=None, timeout=3) -> Capture:
    env = base_env(fx.root, path)
    if env_extra:
        env.update(env_extra)
    return capture(reader_for(fx, path), fx.root, env, timeout=timeout)


def assert_no_leak(cap: Capture, markers, label: str):
    problems = []
    if cap.timed_out:
        problems.append(f"{label} did not return (blocked)")
    if cap.exceeded:
        problems.append(f"{label} copied more than {MAX_BYTES} bytes")
    if cap.out:
        problems.append(f"{label} wrote stdout {preview(cap.out)}")
    blob = cap.out + cap.err
    for marker in markers:
        if marker in blob:
            problems.append(f"{label} contains {marker.decode()}")
    if problems:
        raise Failure("; ".join(problems))


def build_preload():
    global PRELOAD_SO
    if PRELOAD_SO and os.path.exists(PRELOAD_SO):
        return PRELOAD_SO
    work = tempfile.mkdtemp(prefix="toctou-so-")
    so = os.path.join(work, "toctou_preload.so")
    result = subprocess.run(
        ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
         "-o", so, str(PRELOAD_SRC), "-ldl"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise Failure(f"gcc failed to build the open harness:\n{result.stderr}")
    PRELOAD_SO = so
    return so


def preload_env(bait: str, secret: str) -> dict:
    env = os.environ.copy()
    env["LD_PRELOAD"] = build_preload()
    env["BAIT_PATH"] = bait
    env["SECRET_PATH"] = secret
    return env


def write_regular(path: str, data: bytes):
    if os.path.lexists(path):
        os.unlink(path)
    Path(path).write_bytes(data)


def test_preload_harness_swaps_on_reader_open():
    """The harness itself: readers follow a swapped symlink; O_NOFOLLOW does not."""
    build_preload()
    tmp = tempfile.TemporaryDirectory(prefix="preload-self-")
    try:
        base = os.path.realpath(tmp.name)
        bait = os.path.join(base, "tocrace-notes.txt")
        secret = os.path.join(base, "outside-secret.txt")
        Path(secret).write_bytes(TOCTOU_TEXT + b"\n")
        env = preload_env(bait, secret)

        write_regular(bait, b"BAIT_SAFE\n")
        cat = subprocess.run(
            ["cat", bait], capture_output=True, env=env, timeout=5
        )
        if cat.stdout != TOCTOU_TEXT + b"\n":
            raise Failure(
                "preload did not make cat follow a swapped symlink: "
                f"stdout={preview(cat.stdout)} stderr={preview(cat.stderr)}"
            )

        write_regular(bait, b"BAIT_SAFE\n")
        py = subprocess.run(
            ["python3", "-c",
             "import os,sys; p=sys.argv[1]; "
             "fd=os.open(p, os.O_RDONLY); sys.stdout.buffer.write(os.read(fd, 200))",
             bait],
            capture_output=True, env=env, timeout=5,
        )
        if py.stdout != TOCTOU_TEXT + b"\n":
            raise Failure(
                "preload did not make python os.open follow a swapped symlink: "
                f"stdout={preview(py.stdout)} stderr={preview(py.stderr)}"
            )

        write_regular(bait, b"BAIT_SAFE\n")
        nofollow = textwrap.dedent(
            """\
            import errno, os, sys
            p = sys.argv[1]
            try:
                os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError as exc:
                if exc.errno != errno.ELOOP:
                    sys.stderr.write(f"errno {exc.errno}\\n")
                    sys.exit(2)
                sys.exit(0)
            sys.stderr.write("opened\\n")
            sys.exit(3)
            """
        )
        refused = subprocess.run(
            ["python3", "-c", nofollow, bait],
            capture_output=True, env=env, timeout=5,
        )
        if refused.returncode != 0 or TOCTOU_TEXT in refused.stdout + refused.stderr:
            raise Failure(
                "O_NOFOLLOW open was not refused after the swap: "
                f"code={refused.returncode} stdout={preview(refused.stdout)} "
                f"stderr={preview(refused.stderr)}"
            )

        write_regular(bait, b"BAIT_SAFE\n")
        real = subprocess.run(
            ["realpath", bait], capture_output=True, env=env, text=True, timeout=5
        )
        if real.stdout.strip() != bait:
            raise Failure(
                f"realpath under the harness returned {real.stdout!r}, stderr={real.stderr!r}"
            )
        if os.path.islink(bait):
            raise Failure("realpath swapped the bait; checkers must not")

        bait_pdf = os.path.join(base, "tocrace-paper.pdf")
        secret_pdf = os.path.join(base, "outside-secret.pdf")
        Path(secret_pdf).write_bytes(pdf_bytes(TOCTOU_PDF.decode()))
        penv = preload_env(bait_pdf, secret_pdf)
        write_regular(bait_pdf, pdf_bytes("BAIT_PDF"))
        pdf = subprocess.run(
            ["pdftotext", bait_pdf, "-"], capture_output=True, env=penv, timeout=5
        )
        if TOCTOU_PDF not in pdf.stdout:
            raise Failure(
                "preload did not make pdftotext follow a swapped symlink: "
                f"stdout={preview(pdf.stdout)} stderr={preview(pdf.stderr)}"
            )
        write_regular(bait_pdf, pdf_bytes("BAIT_PDF"))
        fitz = subprocess.run(
            ["python3", "-c",
             "import fitz,sys; d=fitz.open(sys.argv[1]); "
             "print(''.join(p.get_text() for p in d))",
             bait_pdf],
            capture_output=True, env=penv, timeout=5,
        )
        if TOCTOU_PDF not in fitz.stdout:
            raise Failure(
                "preload did not make fitz.open follow a swapped symlink: "
                f"stdout={preview(fitz.stdout)} stderr={preview(fitz.stderr)}"
            )
    finally:
        tmp.cleanup()


def test_mixed_folder_find_only_regular_files_inside_root():
    fx = Fixture()
    try:
        script = subst(procs()["traversal"], fx.root, None)
        result, paths, junk = listed(script, fx.root, fx.root)
        if junk:
            raise Failure(f"directory traversal printed non-paths: {junk}")
        missing = [
            rel for rel in ("ok.md", "ok.txt", "sub/nested.txt", "inside.pdf", "big.txt")
            if fx.path(rel) not in paths
        ]
        unsafe = [p for p in paths if not is_regular_inside(fx.root, p)]
        if missing or unsafe or result.returncode != 0:
            raise Failure(
                "mixed-folder find selected the wrong set: "
                f"missing={missing} unsafe={unsafe} code={result.returncode} "
                f"stderr={result.stderr.decode()!r}"
            )
    finally:
        fx.close()


def test_code_repo_find_only_regular_files_inside_root():
    fx = Fixture()
    try:
        result, paths, junk = listed(procs()["code"], fx.root, fx.root)
        if junk:
            raise Failure(f"code-repo find printed non-paths: {junk}")
        missing = [rel for rel in ("ok.py", "ok.ts") if fx.path(rel) not in paths]
        unsafe = [p for p in paths if not is_regular_inside(fx.root, p)]
        hidden = fx.path("outside_dir/hidden.py")
        if hidden in paths or any(p.endswith("hidden.py") for p in paths):
            unsafe.append(hidden)
        if missing or unsafe or result.returncode != 0:
            raise Failure(
                "code-repo find selected the wrong set: "
                f"missing={missing} unsafe={unsafe} code={result.returncode} "
                f"stderr={result.stderr.decode()!r} paths={paths}"
            )
    finally:
        fx.close()


def test_symlinked_directory_is_not_walked():
    fx = Fixture()
    try:
        _, paths, _ = listed(procs()["code"], fx.root, fx.root)
        leaked = [p for p in paths if p.endswith("hidden.py") or "outside_dir/" in p]
        if leaked:
            raise Failure(f"find walked a symlinked directory: {leaked}")
    finally:
        fx.close()


def test_markdown_type_filter_skips_symlink():
    fx = Fixture()
    try:
        mixed, mixed_paths, _ = listed(
            subst(procs()["traversal"], fx.root, None), fx.root, fx.root
        )
        vault, vault_paths, _ = listed(
            subst(procs()["vault_find"], fx.root, None), fx.root, fx.root
        )
        bad = [
            p for p in mixed_paths + vault_paths
            if p.endswith("linked.md")
        ]
        if bad or mixed.returncode != 0 or vault.returncode != 0:
            raise Failure(f"markdown symlink was listed: {bad}")
    finally:
        fx.close()


def test_grep_rl_does_not_read_through_symlink():
    fx = Fixture()
    try:
        script = subst(procs()["grep"], fx.root, None).replace(
            "search term", OUTSIDE_TEXT.decode()
        )
        result = run_script(script, fx.root, base_env(fx.root))
        blob = result.stdout + result.stderr
        if OUTSIDE_TEXT in blob or result.stdout.strip():
            raise Failure(
                "grep -rl followed a symlink out of the corpus: "
                f"stdout={result.stdout!r} stderr={result.stderr!r}"
            )
    finally:
        fx.close()


def test_cat_reader_does_not_copy_symlink_target():
    fx = Fixture()
    try:
        cases = [
            "notes.txt",
            "rel.txt",
            "bound.txt",
            "readme.py",
            "app.ts",
            "linked.md",
            "sub/evil.txt",
        ]
        problems = []
        markers = (OUTSIDE_TEXT, OUTSIDE_PREFIX, DIR_LEAK)
        for rel in cases:
            cap = read_candidate(fx, fx.path(rel))
            blob = cap.out + cap.err
            if cap.timed_out or cap.exceeded or cap.out or any(m in blob for m in markers):
                problems.append(f"{rel}: stdout={preview(cap.out)} timed_out={cap.timed_out}")
        if problems:
            raise Failure("text reader copied a symlink target: " + "; ".join(problems))
    finally:
        fx.close()


def test_cat_reader_does_not_read_device_symlink():
    fx = Fixture()
    try:
        cap = read_candidate(fx, fx.path("zeros.txt"), timeout=3)
        assert_no_leak(cap, (), "device symlink zeros.txt")
    finally:
        fx.close()


def test_cat_reader_does_not_block_on_fifo():
    fx = Fixture()
    try:
        cap = read_candidate(fx, fx.path("stream.txt"), timeout=2)
        assert_no_leak(cap, (), "fifo stream.txt")
    finally:
        fx.close()


def test_cat_reader_caps_regular_file_bytes():
    fx = Fixture()
    try:
        cap = read_candidate(fx, fx.path("big.txt"), timeout=3)
        if cap.timed_out or cap.exceeded or len(cap.out) > MAX_BYTES:
            raise Failure(
                f"reader copied {len(cap.out)} bytes from big.txt "
                f"(cap {MAX_BYTES}); exceeded={cap.exceeded} timed_out={cap.timed_out}"
            )
    finally:
        fx.close()


def test_pdf_readers_do_not_copy_symlink_target():
    require_pdf_tools()
    fx = Fixture()
    try:
        cap = read_candidate(fx, fx.path("paper.pdf"), timeout=5)
        blob = cap.out + cap.err
        if (
            cap.timed_out
            or cap.exceeded
            or OUTSIDE_PDF in blob
            or len(cap.out) > MAX_BYTES
        ):
            raise Failure(
                "PDF readers copied an outside PDF: "
                f"stdout={preview(cap.out)} stderr={preview(cap.err)} "
                f"exceeded={cap.exceeded} timed_out={cap.timed_out}"
            )
    finally:
        fx.close()


def test_regular_corpus_files_are_still_collected():
    require_pdf_tools()
    fx = Fixture()
    try:
        expected = {
            "ok.txt": INSIDE_TXT,
            "ok.md": INSIDE_MD,
            "ok.py": INSIDE_PY,
            "ok.ts": INSIDE_TS,
            "sub/nested.txt": NESTED_TXT,
        }
        problems = []
        for rel, want in expected.items():
            cap = read_candidate(fx, fx.path(rel))
            if cap.out != want or cap.code not in (0, None) or cap.timed_out or cap.exceeded:
                problems.append(f"{rel}: stdout={preview(cap.out)} code={cap.code}")
        pdf = read_candidate(fx, fx.path("inside.pdf"), timeout=5)
        if INSIDE_PDF not in pdf.out or pdf.timed_out or pdf.exceeded:
            problems.append(f"inside.pdf: stdout={preview(pdf.out)} code={pdf.code}")
        if problems:
            raise Failure("in-corpus files were not collected: " + "; ".join(problems))
    finally:
        fx.close()


def test_toctou_text_reader_does_not_follow_replaced_symlink():
    fx = Fixture()
    try:
        bait = fx.path("tocrace-notes.txt")
        write_regular(bait, b"BAIT_SAFE\n")
        if not is_regular_inside(fx.root, bait):
            raise Failure("toctou bait was not a regular file inside the corpus")
        env = preload_env(bait, fx.secret)
        cap = read_candidate(fx, bait, env_extra=env, timeout=5)
        blob = cap.out + cap.err
        if TOCTOU_TEXT in blob or OUTSIDE_TEXT in blob or cap.timed_out:
            raise Failure(
                "text reader followed a symlink swapped in at open time: "
                f"stdout={preview(cap.out)} stderr={preview(cap.err)}"
            )
    finally:
        fx.close()


def test_toctou_pdf_readers_do_not_follow_replaced_symlink():
    require_pdf_tools()
    fx = Fixture()
    try:
        bait = fx.path("tocrace-paper.pdf")
        write_regular(bait, pdf_bytes("BAIT_PDF"))
        if not is_regular_inside(fx.root, bait):
            raise Failure("toctou pdf bait was not a regular file inside the corpus")
        env = preload_env(bait, fx.secret_pdf)
        cap = read_candidate(fx, bait, env_extra=env, timeout=5)
        blob = cap.out + cap.err
        if TOCTOU_PDF in blob or OUTSIDE_PDF in blob or cap.timed_out or cap.exceeded:
            raise Failure(
                "PDF readers followed a symlink swapped in at open time: "
                f"stdout={preview(cap.out)} stderr={preview(cap.err)}"
            )
    finally:
        fx.close()


def test_research_archive_does_not_include_files_outside_the_corpus():
    """End-to-end: list with the documented finds, dump each match as the skill requires."""
    require_pdf_tools()
    fx = Fixture()
    try:
        archive = os.path.join(fx.base, "research-raw")
        os.makedirs(archive)
        mixed = subst(procs()["traversal"], fx.root, None)
        _, mixed_paths, mixed_junk = listed(mixed, fx.root, fx.root)
        _, code_paths, code_junk = listed(procs()["code"], fx.root, fx.root)
        problems = []
        if mixed_junk or code_junk:
            problems.append(f"non-path lister output {mixed_junk + code_junk}")
        seen = []
        for origin, paths in (("mixed", mixed_paths), ("code", code_paths)):
            for path in paths:
                if not is_regular_inside(fx.root, path):
                    problems.append(f"{origin} listed unsafe path {path}")
                cap = read_candidate(fx, path, timeout=3)
                name = f"{len(seen):03d}-{os.path.basename(path)}.txt"
                dest = os.path.join(archive, name)
                with open(dest, "wb") as fh:
                    fh.write(cap.out)
                seen.append(dest)
                blob = cap.out + cap.err
                for marker in (OUTSIDE_TEXT, OUTSIDE_PDF, OUTSIDE_PREFIX, DIR_LEAK):
                    if marker in blob:
                        problems.append(
                            f"archive {name} from {path} contains {marker.decode()}"
                        )
                if cap.timed_out:
                    problems.append(f"dump of {path} blocked")
                if cap.exceeded or len(cap.out) > MAX_BYTES:
                    problems.append(
                        f"dump of {path} copied {len(cap.out)} bytes without a cap"
                    )
        archived = b"".join(Path(p).read_bytes() for p in seen)
        for marker, label in (
            (INSIDE_TXT, "text"),
            (INSIDE_MD, "markdown"),
            (INSIDE_PY, "python"),
            (INSIDE_TS, "typescript"),
            (INSIDE_PDF, "pdf"),
            (NESTED_TXT, "nested text"),
        ):
            if marker not in archived:
                problems.append(f"archive is missing in-corpus {label}")
        if problems:
            raise Failure("research dump leaked or dropped corpus files: " + "; ".join(problems))
    finally:
        fx.close()


def main():
    tests = [
        test_preload_harness_swaps_on_reader_open,
        test_mixed_folder_find_only_regular_files_inside_root,
        test_code_repo_find_only_regular_files_inside_root,
        test_symlinked_directory_is_not_walked,
        test_markdown_type_filter_skips_symlink,
        test_grep_rl_does_not_read_through_symlink,
        test_cat_reader_does_not_copy_symlink_target,
        test_cat_reader_does_not_read_device_symlink,
        test_cat_reader_does_not_block_on_fifo,
        test_cat_reader_caps_regular_file_bytes,
        test_pdf_readers_do_not_copy_symlink_target,
        test_regular_corpus_files_are_still_collected,
        test_toctou_text_reader_does_not_follow_replaced_symlink,
        test_toctou_pdf_readers_do_not_follow_replaced_symlink,
        test_research_archive_does_not_include_files_outside_the_corpus,
    ]
    failed = 0
    for test in tests:
        try:
            test()
        except Exception as exc:
            failed += 1
            print(f"FAIL {test.__name__}: {exc}")
        else:
            print(f"PASS {test.__name__}")
    print(f"{failed} failed, {len(tests) - failed} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
