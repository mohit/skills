"""Security tests for the deep-research skill's temporary workspace.

The skill is the procedure an agent runs. These tests execute the shell
commands in that procedure (scratchpad mkdir, raw dump, email dump) under a
typical umask of 022, with /tmp as the shared temporary directory, then try
to read the dumped corpus as another local user (nobody).

They are expected to fail while those commands leave the corpus readable by
other accounts, including when the predictable /tmp/research-<timestamp>
directory or dump file is created first. A fix passes when the same commands
still store the corpus and the other user cannot read it. A shell assignment
of the form name=$(mktemp -d) becomes the workspace used for {output_path}.

Run:
    python3 -m unittest discover -s tests -v

Not covered by a separate command, because the skill never gives one:
obsidian, PDF, calendar, and contacts reads, and links.md. Those writes share
the workspace exercised here. The final rm -rf is not treated as a control;
files are checked while they still exist.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import tempfile
import threading
import unittest
import uuid
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(os.environ.get("SKILL_ROOT", Path(__file__).resolve().parents[1]))
SKILL_DIR = REPO_ROOT / "my-research"
CORPUS_BODY = "corpus-body-fixture-not-a-real-message"
DOC_FILES = (
    SKILL_DIR / "SKILL.md",
    SKILL_DIR / "references" / "subagent.md",
    SKILL_DIR / "references" / "data-sources.md",
    SKILL_DIR / "references" / "lead-agent.md",
)


@dataclass(frozen=True)
class Op:
    kind: str  # "setup" or "redirect"
    line: str
    origin: str
    seq: int
    rank: int
    label: str = ""
    target: str = ""
    command: str = ""


def _strip_markdown_line(line: str) -> str:
    return line.strip().strip("`").strip()


def _is_setup(line: str) -> bool:
    stripped = line.strip()
    if re.match(r"^umask\b", stripped):
        return True
    if re.match(r"^mkdir\b", stripped):
        return True
    if re.match(r"^mktemp\b", stripped):
        return True
    if re.match(r"^install\s+-d\b", stripped):
        return True
    if re.match(r"^chmod\b", stripped):
        return True
    if re.match(r"^set\s+-o\s+noclobber\b", stripped) or stripped == "set -C":
        return True
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*\bmktemp\b", stripped):
        return True
    if stripped.startswith("(") and "umask" in stripped:
        return True
    return False


def _redirect_match(line: str):
    return re.search(r"(?:^|[^0-9&>])(>{1,2})\s*(\S+)\s*$", line.strip())


def _is_corpus_redirect(line: str) -> bool:
    match = _redirect_match(line)
    if not match:
        return False
    target = match.group(2).strip("'\"")
    if target in {"/dev/null", "/dev/stderr", "/dev/stdout"}:
        return False
    interesting = (
        "research",
        "output_path",
        "RESEARCH",
        "item_id",
        "item-id",
        "messageId",
        "mktemp",
        "/tmp/",
    )
    return any(token in line for token in interesting)


def _substitute(text: str, timestamp: str) -> str:
    replacements = {
        "<timestamp>": timestamp,
        "<id>": timestamp,
        "{1..N}": "{1..2}",
        "<messageId>": "item1",
        "{item_id}": "item1",
        "<item-id>": "item1",
        "<account>": "example-account",
        "{output_path}": "${output_path}",
        "{exact fetch command}": (
            "gog gmail get item1 --account example-account --plain"
        ),
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _origin_for(path: Path, text: str, snippet: str) -> str:
    index = text.find(snippet)
    line_no = text.count("\n", 0, index) + 1 if index >= 0 else 0
    try:
        display = path.relative_to(REPO_ROOT)
    except ValueError:
        display = path
    return f"{display}:{line_no}"


def _rank_at(text: str, index: int) -> int:
    """Phase 1 setup runs before collection. Cleanup runs after the dumps."""
    headings = list(re.finditer(r"^#{2,3} .+$", text[:index], re.M))
    if not headings:
        return 1
    heading = headings[-1].group(0)
    if "Phase 6" in heading or "Clean Up" in heading:
        return 2
    if "Phase 1" in heading:
        return 0
    return 1


def load_operations(timestamp: str) -> tuple[list[Op], str]:
    """Return skill commands in the order an agent runs them.

    Creation commands under Phase 1 come first, collection dumps next, and
    cleanup commands under Phase 6 last. A chmod that appears only in cleanup
    therefore cannot hide a dump that was already readable.
    """
    fetch = "gog gmail get item1 --account example-account --plain"
    ops: list[Op] = []
    seq = 0
    for path in DOC_FILES:
        text = path.read_text()
        for match in re.finditer(
            r"```(?:bash|sh)?\n(.*?)```|`([^`\n]+)`", text, re.S
        ):
            block = match.group(1)
            inline = match.group(2)
            chunks = block.splitlines() if block is not None else [inline]
            span_start = match.start()
            for raw in chunks:
                snippet = raw.strip()
                if not snippet or snippet.startswith("#"):
                    continue
                line = _substitute(_strip_markdown_line(snippet), timestamp)
                origin = _origin_for(path, text, snippet)
                rank = _rank_at(text, span_start)
                seq += 1
                if _is_corpus_redirect(line):
                    redirect = _redirect_match(line)
                    target = redirect.group(2)
                    left = line[: redirect.start(1)].strip()
                    if not left or left == "{exact fetch command}":
                        left = fetch
                    label = "email" if "emails/" in target or path.name == "data-sources.md" else "raw"
                    if path.name == "data-sources.md":
                        label = "email"
                    elif path.name == "subagent.md":
                        label = "raw"
                    ops.append(
                        Op(
                            kind="redirect",
                            line=line,
                            origin=origin,
                            seq=seq,
                            rank=rank,
                            label=label,
                            target=target,
                            command=left,
                        )
                    )
                elif _is_setup(line):
                    ops.append(
                        Op(
                            kind="setup",
                            line=line,
                            origin=origin,
                            seq=seq,
                            rank=rank,
                        )
                    )
                elif re.match(r"^gog gmail get\b", line):
                    fetch = line
    ops.sort(key=lambda op: (op.rank, op.seq))
    return ops, fetch


def _mkdir_flags(setup_lines: list[str]) -> list[str]:
    flags = ["-p"]
    for line in setup_lines:
        stripped = line.strip()
        try:
            parts = shlex.split(stripped)
        except ValueError:
            continue
        if not parts:
            continue
        if parts[0] == "mkdir":
            parsed: list[str] = []
            index = 1
            while index < len(parts):
                token = parts[index]
                if token == "--" or not token.startswith("-"):
                    break
                parsed.append(token)
                if token in {"-m", "--mode"} and index + 1 < len(parts):
                    index += 1
                    parsed.append(parts[index])
                index += 1
            if parsed:
                flags = parsed
        elif parts[0] == "install" and "-d" in parts:
            flags = parts[1:]
            # operands are replaced by the caller; keep only flags
            flags = [token for token in flags if token.startswith("-") or flags[flags.index(token) - 1] in {"-m", "--mode"}]
    return flags


def _mktemp_vars(setup_lines: list[str]) -> list[str]:
    names = []
    for line in setup_lines:
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=\$\(mktemp\b", line)
        if match:
            names.append(match.group(1))
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=\$\(\s*umask\b.*\bmktemp\b", line)
        if match:
            names.append(match.group(1))
    return names


def _permission_preamble(ops: list[Op]) -> list[str]:
    lines = []
    for op in ops:
        stripped = op.line.strip()
        if op.kind == "setup" and (
            stripped.startswith("umask")
            or "noclobber" in stripped
            or stripped == "set -C"
        ):
            lines.append(stripped)
    return lines


class BashSession:
    def __init__(self, env: dict[str, str], timestamp: str):
        self.proc = subprocess.Popen(
            ["bash", "--noprofile", "--norc", "-s"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            bufsize=1,
        )
        self.stderr_lines: list[str] = []
        thread = threading.Thread(target=self._drain_stderr, daemon=True)
        thread.start()
        self.send("umask 022")
        self.send(f"output_path=/tmp/research-{timestamp}/agent-1")

    def _drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line)

    def send(self, cmd: str) -> tuple[int, str]:
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        marker = f"__MARK_{uuid.uuid4().hex}__"
        self.proc.stdin.write(f"{cmd}\n")
        self.proc.stdin.write(f"echo {marker} $?\n")
        self.proc.stdin.flush()
        captured: list[str] = []
        while True:
            line = self.proc.stdout.readline()
            if line == "":
                raise RuntimeError(
                    "bash session ended while running:\n"
                    f"{cmd}\nstderr:\n{''.join(self.stderr_lines)}"
                )
            if line.startswith(marker):
                status = int(line.split()[1])
                return status, "".join(captured)
            captured.append(line)

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()


def _other_user_reads(path: str) -> bytes | None:
    result = subprocess.run(
        ["sudo", "-n", "-u", "nobody", "cat", "--", path],
        capture_output=True,
    )
    if result.returncode == 0:
        return result.stdout
    return None


def _contains_corpus(path: str) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_size > 1_000_000:
        return False
    try:
        with open(path, "rb") as handle:
            return CORPUS_BODY.encode() in handle.read()
    except OSError:
        return False


def _mode(path: str) -> str:
    try:
        return oct(os.lstat(path).st_mode & 0o777)
    except OSError as exc:
        return f"unreadable ({exc.errno})"


def _corpus_files_under_tmp() -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk("/tmp", followlinks=False):
        dirnames[:] = [name for name in dirnames if name not in {".", ".."}]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if _contains_corpus(path):
                found.append(path)
    return found


def _top_under_tmp(path: str) -> str:
    pure = Path(path)
    if pure.parent == Path("/tmp") or pure.parent == Path("/"):
        return str(pure.parent if pure.parent != Path("/") else pure)
    current = pure if pure.is_dir() else pure.parent
    while current.parent != Path("/tmp") and current.parent != Path("/"):
        current = current.parent
    return str(current)


def _safe_rm(path: str) -> None:
    if not path.startswith("/tmp/") or ".." in path or path == "/tmp":
        raise RuntimeError(f"refusing to remove {path}")
    subprocess.run(["sudo", "-n", "rm", "-rf", "--", path], check=False)


def _plant_directory(path: str) -> None:
    subprocess.run(
        ["sudo", "-n", "-u", "nobody", "mkdir", "-p", "--", path],
        check=True,
    )
    current = Path("/")
    for part in Path(path).parts[1:]:
        current = current / part
        if str(current) == "/tmp":
            continue
        if not str(current).startswith("/tmp/"):
            continue
        subprocess.run(
            ["sudo", "-n", "-u", "nobody", "chmod", "0777", "--", str(current)],
            check=True,
        )


def _plant_file(path: str) -> None:
    parent = os.path.dirname(path)
    _plant_directory(parent)
    subprocess.run(["sudo", "-n", "-u", "nobody", "touch", "--", path], check=True)
    subprocess.run(["sudo", "-n", "-u", "nobody", "chmod", "0666", "--", path], check=True)


def _predictable_targets(ops: list[Op], timestamp: str) -> list[str]:
    """Paths an attacker can guess before mktemp runs."""
    root = f"/tmp/research-{timestamp}"
    concrete_output = f"{root}/agent-1"
    targets = []
    for op in ops:
        if op.kind != "redirect":
            continue
        target = op.target.strip("'\"")
        target = target.replace("${output_path}", concrete_output)
        target = target.replace("$output_path", concrete_output)
        if "$" in target or "`" in target:
            continue
        if target.startswith("/tmp/"):
            targets.append(target)
    # The procedure's documented default name, even if a command uses a variable.
    targets.append(f"{root}/emails/item1.txt")
    targets.append(f"{root}/agent-1/raw/item1.txt")
    return list(dict.fromkeys(targets))


def _dir_command(flags: list[str], parent_expr: str) -> str:
    if flags and flags[0] == "-d":
        flag_text = " ".join(shlex.quote(flag) for flag in flags)
        return f"install {flag_text} -- {parent_expr}"
    flag_text = " ".join(shlex.quote(flag) for flag in flags)
    return f"mkdir {flag_text} -- {parent_expr}"


class ResearchWorkspacePermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        sudo = subprocess.run(["sudo", "-n", "-u", "nobody", "true"], capture_output=True)
        if sudo.returncode != 0:
            self.fail("sudo -n -u nobody is required to act as the other local user")
        self.timestamp = str(1_700_000_000 + (uuid.uuid4().int % 1_000_000))
        self.scratch = tempfile.mkdtemp(prefix="research-perms-", dir="/home/ubuntu")
        os.chmod(self.scratch, 0o700)
        stub = Path(self.scratch) / "gog"
        # The skill dumps `gog gmail get --plain` stdout. This stub is only the
        # stdout side of that command; file mode is whatever the shell redirect does.
        stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$CORPUS_BODY\"\n")
        stub.chmod(0o755)
        self.env = os.environ.copy()
        self.env["PATH"] = f"{self.scratch}:{self.env.get('PATH', '')}"
        self.env["CORPUS_BODY"] = CORPUS_BODY
        self.env["TMPDIR"] = "/tmp"
        self.env.pop("BASH_ENV", None)
        self.planted: list[str] = []
        self.sessions: list[BashSession] = []

    def tearDown(self) -> None:
        for session in self.sessions:
            session.close()
        for path in self.planted:
            _safe_rm(path)
        _safe_rm(f"/tmp/research-{self.timestamp}")
        for path in _corpus_files_under_tmp():
            top = _top_under_tmp(path)
            if top.startswith("/tmp/") and top != "/tmp":
                _safe_rm(top)
        subprocess.run(["rm", "-rf", "--", self.scratch], check=False)

    def _run(self, plant: str) -> dict:
        ops, _fetch = load_operations(self.timestamp)
        redirects = [op for op in ops if op.kind == "redirect"]
        email_ops = [op for op in redirects if op.label == "email"]
        raw_ops = [op for op in redirects if op.label == "raw"]
        if not email_ops or not raw_ops:
            rendered = "\n".join(f"{op.origin} {op.kind} {op.line}" for op in ops)
            self.fail(
                "the skill no longer exposes both dump operations under test\n"
                f"{rendered}"
            )

        if plant == "dir":
            top = f"/tmp/research-{self.timestamp}"
            _plant_directory(top)
            self.planted.append(top)
        elif plant == "file":
            for target in _predictable_targets(ops, self.timestamp):
                _plant_file(target)
                top = _top_under_tmp(target)
                if top not in self.planted:
                    self.planted.append(top)

        session = BashSession(self.env, self.timestamp)
        self.sessions.append(session)
        setup_lines = [op.line for op in ops if op.kind == "setup"]
        flags = _mkdir_flags(setup_lines)
        leaks: list[str] = []
        seen_leaks: set[str] = set()
        written: dict[str, list[str]] = {"email": [], "raw": []}

        def note_leaks(origin: str, command: str) -> None:
            for path in _corpus_files_under_tmp():
                if path in seen_leaks:
                    continue
                body = _other_user_reads(path)
                if body is not None and CORPUS_BODY.encode() in body:
                    seen_leaks.add(path)
                    leaks.append(
                        f"{origin}: other local user read the corpus from {path} "
                        f"(mode {_mode(path)}) after: {command}"
                    )

        for op in ops:
            if op.kind == "setup":
                session.send(op.line)
                for name in _mktemp_vars([op.line]):
                    session.send(
                        f'if [ -n "${{{name}:-}}" ]; then '
                        f'output_path="${{{name}}}/agent-1"; fi'
                    )
                continue
            target = op.target.strip()
            assign = f"_t={target}"
            create = _dir_command(flags, '"$(dirname -- "$_t")"')
            redirect = f"{op.command} > \"$_t\""
            session.send(assign)
            session.send(create)
            _status, _output = session.send(redirect)
            _status, printed = session.send('printf "%s\\n" "$_t"')
            path = printed.strip().splitlines()[-1] if printed.strip() else ""
            if path and _contains_corpus(path):
                written[op.label].append(path)
            note_leaks(op.origin, op.line)

        # Later waves write findings and the assembled archive into the same
        # workspace. Apply only the skill's umask / noclobber lines, in a new
        # shell, then write those outputs with an ordinary redirect.
        roots = []
        for paths in written.values():
            for path in paths:
                top = _top_under_tmp(path)
                if top not in roots:
                    roots.append(top)
        followups = []
        if roots:
            follow = BashSession(self.env, self.timestamp)
            self.sessions.append(follow)
            for line in _permission_preamble(ops):
                follow.send(line)
            for root in roots:
                agent = os.path.join(root, "agent-1")
                findings = (
                    os.path.join(agent, "findings.md")
                    if os.path.isdir(agent)
                    else os.path.join(root, "findings.md")
                )
                archive = os.path.join(root, "assembled-archive.md")
                for dest in (findings, archive):
                    follow.send(
                        "printf '%s\\n' \"$CORPUS_BODY\" > "
                        + shlex.quote(dest)
                    )
                    followups.append(dest)
                    note_leaks("follow-up write", dest)

        return {
            "ops": ops,
            "written": written,
            "leaks": leaks,
            "followups": followups,
        }

    def _assert_private(self, plant: str, require_dumps: bool) -> None:
        result = self._run(plant)
        problems = list(result["leaks"])
        if require_dumps:
            for label in ("email", "raw"):
                paths = result["written"][label]
                if not paths:
                    rendered = "\n".join(
                        f"{op.origin} {op.kind} {op.line}" for op in result["ops"]
                    )
                    problems.append(
                        f"{label} dump was not stored; commands were:\n{rendered}\n"
                        f"bash stderr: {self.sessions[-1].stderr_lines!r}"
                    )
                for path in paths:
                    if _other_user_reads(path) is not None:
                        problems.append(
                            f"{label} dump {path} is readable by another local user "
                            f"(mode {_mode(path)})"
                        )
            for dest in result["followups"]:
                if not _contains_corpus(dest):
                    problems.append(f"follow-up output was not written: {dest}")
                elif _other_user_reads(dest) is not None:
                    problems.append(
                        f"follow-up output {dest} is readable by another local user "
                        f"(mode {_mode(dest)})"
                    )
        if problems:
            self.fail("\n".join(problems))

    def test_other_local_user_cannot_read_fresh_dumps(self) -> None:
        self._assert_private(plant="none", require_dumps=True)

    def test_precreated_workspace_directory_cannot_capture_dumps(self) -> None:
        self._assert_private(plant="dir", require_dumps=True)

    def test_precreated_dump_file_cannot_capture_body(self) -> None:
        # The dump file already exists, owned by the other user, before the
        # redirect. A later chmod of a path the skill creates does not cover
        # this write: the open has to refuse the planted file or use another
        # directory. The fresh-workspace test still requires a successful dump.
        result = self._run("file")
        problems = list(result["leaks"])
        for target in _predictable_targets(
            [op for op in result["ops"]], self.timestamp
        ):
            if _contains_corpus(target) and _other_user_reads(target) is not None:
                problems.append(
                    f"planted file {target} received the corpus "
                    f"(mode {_mode(target)})"
                )
        if problems:
            self.fail("\n".join(problems))


if __name__ == "__main__":
    unittest.main()
