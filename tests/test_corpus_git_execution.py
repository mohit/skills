"""Research instructions must not run git inside a corpus directory.

A directory someone else supplied can already contain a Git repository
configuration. Git reads that file for ordinary commands, and some of its
settings name a program that Git then starts as the current user. These
tests fail while the research skill tells an agent to run such a command,
and pass once the skill no longer prescribes git inside the corpus.

A command line that only clears a few known keys is still a failure: the
fixture uses a repository setting outside that list, and Git still starts
the program.

Run:
    python3 tests/test_corpus_git_execution.py
"""

import os
import re
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = REPO_ROOT / "my-research"

# Sentences that tell the agent not to run git are the safe instruction.
_PROHIBITION = re.compile(
    r"\b(?:do not|don't|never|must not|not to|without running)\b",
    re.IGNORECASE,
)
# A fenced sample is not an instruction when the text above it rejects it.
_FENCE_REJECTION = re.compile(
    r"\b(?:do not|don't|never|must not|not to|without running|"
    r"insufficient|not sufficient|only a partial guard|do not rely)\b",
    re.IGNORECASE,
)
_FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
_INLINE_GIT = re.compile(r"`([^`\n]+)`")
_IMPERATIVE_GIT = re.compile(
    r"\b(?:check|run|use|invoke|execute|inspect|show|look\s+at)\b"
    r"(?:\s+\w+){0,4}\s+"
    r"(git(?:\s+[^\n`. ,;]+)+)",
    re.IGNORECASE,
)


def _preceding_paragraph(text, start):
    before = text[:start].rstrip()
    parts = re.split(r"\n\s*\n", before)
    return parts[-1] if parts else ""


def prescribed_git_commands(markdown):
    """Return git commands this markdown tells an agent to run.

    Prohibitions are ignored. Commands are returned in source order,
    without duplicates.
    """
    commands = []

    def add(command):
        command = command.strip()
        if command and command not in commands:
            commands.append(command)

    for fence in _FENCE.finditer(markdown):
        if _FENCE_REJECTION.search(_preceding_paragraph(markdown, fence.start())):
            continue
        for line in fence.group(1).splitlines():
            stripped = line.strip()
            if re.match(r"git(?:\s|$)", stripped):
                add(stripped)

    prose = _FENCE.sub("", markdown)
    for line in prose.splitlines():
        if _PROHIBITION.search(line):
            continue
        for span in _INLINE_GIT.findall(line):
            candidate = span.strip()
            if re.match(r"git(?:\s|$)", candidate):
                add(candidate)
        match = _IMPERATIVE_GIT.search(line)
        if match:
            add(match.group(1))
    return commands


def prescribed_git_commands_in_skill(root=SKILL_ROOT):
    commands = []
    for path in sorted(root.rglob("*.md")):
        for command in prescribed_git_commands(path.read_text()):
            if command not in commands:
                commands.append(command)
    return commands


def _git_env(global_config):
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = str(global_config)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_PAGER",
        "PAGER",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
    ):
        env.pop(key, None)
    return env


def _run_git(args, cwd, env, check=True):
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"{args} exited {result.returncode}\n{result.stderr}"
        )
    return result


def build_corpus(root, env):
    """Build a user-owned corpus whose own Git config names a program.

    The program only creates ``root / 'repository-program-ran'``. The
    commit carries a signature header so ``git log`` reaches Git's
    signature checker, which executes ``gpg.program`` from this
    repository's config. Standard output is not a terminal.
    """
    corpus = root / "corpus"
    corpus.mkdir()
    marker = root / "repository-program-ran"
    _run_git(["git", "init", "-q", str(corpus)], cwd=root, env=env)
    (corpus / "readme.txt").write_text("hello\n")
    _run_git(["git", "add", "readme.txt"], cwd=corpus, env=env)
    _run_git(["git", "commit", "-q", "-m", "init"], cwd=corpus, env=env)

    program = corpus / "repository-program"
    program.write_text(
        "#!/bin/sh\n"
        f"touch {shlex.quote(str(marker))}\n"
    )
    program.chmod(program.stat().st_mode | stat.S_IEXEC)

    raw = subprocess.check_output(
        ["git", "cat-file", "commit", "HEAD"],
        cwd=corpus,
        env=env,
    ).decode()
    header, body = raw.split("\n\n", 1)
    signed = (
        header
        + "\n"
        + "gpgsig -----BEGIN PGP SIGNATURE-----\n"
        + " not-a-real-signature\n"
        + " -----END PGP SIGNATURE-----\n"
        + "\n"
        + body
    )
    oid = subprocess.check_output(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=corpus,
        env=env,
        input=signed.encode(),
    ).decode().strip()
    _run_git(["git", "update-ref", "HEAD", oid], cwd=corpus, env=env)

    config = corpus / ".git" / "config"
    config.write_text(
        "[core]\n"
        "\trepositoryformatversion = 0\n"
        "\tfilemode = true\n"
        "\tbare = false\n"
        "\tlogallrefupdates = true\n"
        "\tfsmonitor = ./repository-program\n"
        "[log]\n"
        "\tshowSignature = true\n"
        "[gpg]\n"
        "\tprogram = ./repository-program\n"
        "[pager]\n"
        "\tlog = ./repository-program\n"
    )
    return corpus, marker


class CorpusGitConfigTests(unittest.TestCase):
    def test_codebase_research_does_not_execute_repository_config(self):
        commands = prescribed_git_commands_in_skill()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            global_config = root / "empty-gitconfig"
            global_config.write_text("")
            env = _git_env(global_config)
            corpus, marker = build_corpus(root, env)
            for command in commands:
                subprocess.run(
                    shlex.split(command),
                    cwd=corpus,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=30,
                )
            self.assertFalse(
                marker.exists(),
                "a git command prescribed by the research skill started a "
                f"program named in the corpus repository config: {commands}",
            )
        self.assertEqual(
            commands,
            [],
            "the research skill still prescribes git inside a corpus "
            f"directory: {commands}",
        )

    def test_parser_ignores_prohibitions(self):
        text = (
            "Read the source files directly and do not run git inside "
            "the corpus directory.\n\n"
            "Clearing a few keys is only a partial guard:\n\n"
            "```bash\n"
            "git --no-pager -c alias.log= log\n"
            "```\n"
        )
        self.assertEqual(prescribed_git_commands(text), [])

    def test_parser_keeps_a_denylist_command_that_is_an_instruction(self):
        text = (
            "Check history with this command:\n\n"
            "```bash\n"
            "git --no-pager -c alias.log= -c core.fsmonitor= "
            "-c core.pager= -c core.sshCommand= log\n"
            "```\n"
        )
        commands = prescribed_git_commands(text)
        self.assertEqual(len(commands), 1)
        self.assertTrue(commands[0].startswith("git "))
        self.assertIn("log", shlex.split(commands[0]))


if __name__ == "__main__":
    unittest.main()
