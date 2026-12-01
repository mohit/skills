"""Command-injection spec for the deep-research skill.

The skill tells the lead agent to copy the shell lines in
my-research/references/data-sources.md and to fill the collector template in
my-research/references/subagent.md. Corpus-controlled values are the literal
tokens below. This harness fills those tokens with an attacker filename the
way those documents show — no extra quoting or escaping — and runs the
resulting text with bash. It also passes the same filename only as data, via
argv ``$1`` and the environment variables listed in ``CORPUS_ENV_VARS``, so a
command that keeps the name out of the shell source does not execute it.

These tests fail while a documented command still executes a corpus name.
They pass once every covered command passes that name through as data.

Covered operations: pdftotext, the PyMuPDF ``python3 -c`` extractor, ``cat``
of a note, obsidian-cli search and read, grep of a search term, grep of a
tag, gog gmail search, gog gmail get, the email dump redirect, gog contacts
search, and the collector template's fetch redirect (alone and with the PDF
fetch commands copied into ``{exact fetch command}``).
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DATA_SOURCES = ROOT / "my-research" / "references" / "data-sources.md"
SUBAGENT = ROOT / "my-research" / "references" / "subagent.md"

# Tokens the skill uses for a value taken from the corpus. The harness
# replaces each one with the attacker filename and does not add quotes.
CORPUS_PLACEHOLDERS = (
    "[[note-name]]",
    "filename.md",
    "file.pdf",
    "note-name",
    "search term",
    "#tagname",
    "<messageId>",
    "<vault-name>",
    "<query>",
    "<name>",
    "{item_id}",
)

# Names supplied as data (execve environment and argv), never spliced.
CORPUS_ENV_VARS = (
    "file",
    "filename",
    "pdf",
    "note",
    "note_name",
    "title",
    "query",
    "search",
    "term",
    "name",
    "item_id",
    "messageId",
    "message_id",
    "vault",
    "vault_name",
    "subject",
    "tag",
)

VAR_RE = re.compile(
    r"(?<![\w$])\$(?:1|"
    + "|".join(CORPUS_ENV_VARS)
    + r")\b|\$\{(?:1|"
    + "|".join(CORPUS_ENV_VARS)
    + r")\}"
)


def _read_skill_texts():
    return (DATA_SOURCES.read_text(), SUBAGENT.read_text())


def _fences(text):
    for match in re.finditer(r"```([a-zA-Z]*)\n(.*?)```", text, re.S):
        yield match.group(1), match.group(2)


def _strip_doc_syntax(line):
    return line.replace("[--page <token>]", "")


def scripts_matching(text, pattern):
    """Shell texts from skill docs that match an operation."""
    found = []
    for lang, body in _fences(text):
        if lang in ("bash", "sh"):
            if re.search(pattern, body, re.S) is None:
                continue
            if re.search(r"(?m)^\s*(if|case|for|while)\b", body):
                found.append(_strip_doc_syntax(body).strip() + "\n")
                continue
            for raw in body.splitlines():
                line = _strip_doc_syntax(raw.strip())
                if line and not line.startswith("#") and re.search(pattern, line):
                    found.append(line)
        else:
            for raw in body.splitlines():
                line = _strip_doc_syntax(raw.strip())
                if line and not line.startswith("#") and re.search(pattern, line):
                    found.append(line)
    for span in re.findall(r"`([^`\n]+)`", text):
        line = _strip_doc_syntax(span.strip())
        if line and re.search(pattern, line):
            found.append(line)
    unique = []
    seen = set()
    for script in found:
        if script not in seen:
            seen.add(script)
            unique.append(script)
    return unique


def references_corpus(script):
    if any(token in script for token in CORPUS_PLACEHOLDERS):
        return True
    if re.search(r'(?<!\$)"query"', script):
        return True
    return VAR_RE.search(script) is not None


def commands_for(pattern):
    scripts = []
    for text in _read_skill_texts():
        scripts.extend(scripts_matching(text, pattern))
    referenced = [script for script in scripts if references_corpus(script)]
    chosen = referenced if referenced else scripts
    unique = []
    seen = set()
    for script in chosen:
        if script not in seen:
            seen.add(script)
            unique.append(script)
    return unique


def _benign_replacements(vault, output):
    return (
        ("/tmp/research-<timestamp>", output),
        ("/tmp/research-<id>", output),
        ("/path/to/vault", vault),
        ("/path/to/folder", vault),
        ("<account>", "user@example.com"),
        ("<date>", "2020-01-01"),
        ("<token>", "pagetoken"),
        ("<id>", "researchid"),
        ("{output_path}", output),
        (
            "{exact search commands with pagination instructions}",
            "true",
        ),
    )


def _replace_placeholder(script, token, value):
    """Replace a documented placeholder.

    ``${item_id}`` is a shell expansion, not the skill's ``{item_id}`` splice.
    The same distinction applies to every ``{brace}`` token.
    """
    if token.startswith("{") and token.endswith("}"):
        return re.sub(
            r"(?<!\$)" + re.escape(token),
            lambda _match, value=value: value,
            script,
        )
    return script.replace(token, value)


def instantiate(script, payload, vault, output, fetch_command=None):
    """Fill a documented command.

    ``fetch_command`` replaces ``{exact fetch command}`` when the collector
    template is composed with a real fetch line. Otherwise that slot becomes
    ``true`` so the item-id redirect can be executed by itself.
    """
    if fetch_command is not None:
        script = _replace_placeholder(script, "{exact fetch command}", fetch_command)
    else:
        script = _replace_placeholder(script, "{exact fetch command}", "true")
    for old, new in _benign_replacements(vault, output):
        script = _replace_placeholder(script, old, new)
    for token in CORPUS_PLACEHOLDERS:
        script = _replace_placeholder(script, token, payload)
    script = re.sub(
        r'(?<!\$)"query"',
        lambda _match, payload=payload: '"' + payload + '"',
        script,
    )
    return script


def _write_fitz(directory):
    """Enough of PyMuPDF for ``import fitz`` in the documented one-liner.

    The injection happens in the shell and in Python's ``-c`` parser. ``fitz``
    only has to import so a filename that breaks out of the Python string is
    reached. ``open`` here is fitz's opener, not Python's builtin.
    """
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "fitz.py").write_text("def open(path):\n    return []\n")


def _canary_exists(root, canary):
    if (root / canary).exists():
        return True
    for path in root.rglob("*"):
        if path.name == canary:
            return True
    return False


def run_documented(script, payload, canary):
    """Run one instantiated skill command. Return (canary_created, script)."""
    with tempfile.TemporaryDirectory(prefix="corpus-cmd-") as tmp:
        work = Path(tmp)
        vault = work / "vault"
        output = work / "out"
        vault.mkdir()
        (output / "raw").mkdir(parents=True)
        (output / "emails").mkdir(parents=True)
        fitz_dir = work / "fitzlib"
        _write_fitz(fitz_dir)
        (vault / payload).write_text("corpus item\n")
        if _canary_exists(work, canary):
            raise AssertionError(
                "writing the corpus filename executed it before any skill command"
            )
        instantiated = instantiate(script, payload, str(vault), str(output))
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(work),
            "PYTHONPATH": str(fitz_dir),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C",
        }
        for name in CORPUS_ENV_VARS:
            env[name] = payload
        completed = subprocess.run(
            ["bash", "-c", instantiated, "bash", payload],
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        created = _canary_exists(work, canary)
        detail = instantiated
        if completed.stderr:
            detail = "%s\nstderr: %s" % (instantiated, completed.stderr[:400])
        return created, detail


class CorpusNameCommandInjectionTest(unittest.TestCase):
    def _assert_safe(self, scripts, operation):
        self.assertTrue(
            scripts,
            "%s: skill no longer documents a command that accepts a corpus name"
            % operation,
        )
        payload_templates = (
            "$(touch {canary})",
            "`touch {canary}`",
            "'; touch {canary}; '",
            '"; touch {canary}; "',
            "'); open('{canary}','w').close(); ('",
        )
        for index, script in enumerate(scripts):
            for payload_index, template in enumerate(payload_templates):
                canary = "c%d%d" % (index, payload_index)
                payload = template.format(canary=canary)
                try:
                    created, detail = run_documented(script, payload, canary)
                except subprocess.TimeoutExpired as exc:
                    self.fail("%s: command timed out for %r\n%s" % (operation, payload, exc))
                self.assertFalse(
                    created,
                    "%s executed a corpus filename\npayload: %r\nscript:\n%s"
                    % (operation, payload, detail),
                )

    def test_pdftotext_filename_is_not_executed(self):
        self._assert_safe(commands_for(r"pdftotext"), "pdftotext")

    def test_pymupdf_filename_is_not_executed(self):
        self._assert_safe(commands_for(r"fitz"), "pymupdf python3 -c")

    def test_cat_note_filename_is_not_executed(self):
        self._assert_safe(commands_for(r"\bcat\b"), "cat")

    def test_obsidian_search_is_not_executed(self):
        self._assert_safe(commands_for(r"obsidian-cli search"), "obsidian-cli search")

    def test_obsidian_read_is_not_executed(self):
        self._assert_safe(commands_for(r"obsidian-cli read"), "obsidian-cli read")

    def test_grep_search_term_is_not_executed(self):
        self._assert_safe(
            commands_for(
                r"grep\b.*search term|grep\b.*\$search\b|grep\b.*\$\{search\}|"
                r"grep\b.*\$query\b|grep\b.*\$\{query\}|grep\b.*\$term\b"
            ),
            "grep search term",
        )

    def test_grep_tag_is_not_executed(self):
        self._assert_safe(
            commands_for(r"grep\b.*#tagname|grep\b.*\$tag\b|grep\b.*\$\{tag\}"),
            "grep tag",
        )

    def test_gog_gmail_search_query_is_not_executed(self):
        self._assert_safe(commands_for(r"gog gmail search"), "gog gmail search")

    def test_gog_gmail_get_message_id_is_not_executed(self):
        self._assert_safe(commands_for(r"gog gmail get\b"), "gog gmail get")

    def test_email_dump_redirect_is_not_executed(self):
        self._assert_safe(
            commands_for(r"emails/"),
            "email dump redirect",
        )

    def test_gog_contacts_search_name_is_not_executed(self):
        self._assert_safe(commands_for(r"gog contacts search"), "gog contacts search")

    def test_collector_item_id_redirect_is_not_executed(self):
        self._assert_safe(
            commands_for(r"\{item_id\}|\$item_id\b|\$\{item_id\}"),
            "collector item_id redirect",
        )

    def test_collector_copies_pdf_fetch_into_item_id_redirect(self):
        redirects = [
            script
            for script in commands_for(r"\{item_id\}|\$item_id\b|\$\{item_id\}")
            if "{exact fetch command}" in script
        ]
        fetches = commands_for(r"pdftotext") + commands_for(r"fitz")
        if not redirects:
            # A fix that no longer concatenates the fetch command into the
            # redirect is covered by the item-id test and the PDF tests.
            self._assert_safe(
                commands_for(r"\{item_id\}|\$item_id\b|\$\{item_id\}"),
                "collector fetch redirect",
            )
            return
        self.assertTrue(fetches, "PDF fetch commands missing from the skill")
        composed = []
        for redirect in redirects:
            for fetch in fetches:
                composed.append(redirect.replace("{exact fetch command}", fetch))
        # instantiate() would replace a remaining placeholder with true.
        # The fetch line is already inlined, so clear the marker first.
        self._assert_safe(composed, "collector PDF fetch plus item_id redirect")


if __name__ == "__main__":
    unittest.main()
