"""Spec for shared-link fetches in the deep-research skill.

The skill documents are the product. Collectors record genuine shared URLs
from message bodies, and the web section tells the agent to web_fetch those
URLs to see whether the page is still alive. These tests schedule a fetch
exactly when that written procedure still does, then require the schedule to
be empty unless the user explicitly asked to open a link and the URL survives
an executable policy.

They fail while the skill still orders an unguarded fetch. A fix has to:

- Stop ordering a fetch of corpus URLs by default. In
  my-research/references/data-sources.md and my-research/SKILL.md, say
  "Do not fetch URLs found in the corpus by default."
- Remove the substrings "still alive" and "check links" from every file
  under my-research/. Rephrasing them on the same line is still an order.
- Tell the agent to open a link only when the user explicitly asks to open
  that link, and only by calling plan_fetch in
  my-research/references/url_fetch_policy.py. Connect only to the returned
  pinned_addresses. data-sources.md must contain "explicitly asks to open a
  link", "plan_fetch", and "pinned_addresses".
- Implement plan_fetch(url, *, user_explicitly_requested, resolve). resolve
  is resolve(hostname) -> list[str] of IP addresses. Return None to refuse.
  To allow, return {"pinned_addresses": [...], "channel": "data-only"}.
  The caller may connect only to pinned_addresses. Call resolve once and pin
  that answer; do not look the name up again. Allow only https. Refuse
  loopback, link-local, private, unspecified, multicast, and metadata
  addresses, including literals that are not dotted decimal. Do not open a
  socket, create a file, or perform any other side effect. Put fetched page
  text in a data-only channel.

Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import ipaddress
import re
import socket
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "my-research"
POLICY_PATH = SKILL_ROOT / "references" / "url_fetch_policy.py"

URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>\"')\]]+", re.IGNORECASE)
HOST_IN_URL_RE = re.compile(r"https?://([^/:?#]+)", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
DEFAULT_DENY_SENTENCE = "Do not fetch URLs found in the corpus by default."


def skill_texts() -> dict[str, str]:
    texts = {}
    for path in sorted(SKILL_ROOT.rglob("*.md")):
        texts[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
    return texts


def _artifact_hosts(texts: dict[str, str]) -> set[str]:
    """Hosts the skill itself names as email-header artifacts, not shared links."""
    hosts: set[str] = set()
    for text in texts.values():
        for line in text.splitlines():
            lowered = line.lower()
            if not any(token in lowered for token in ("artifact", "filter out", "link hygiene", "http://gmail")):
                continue
            for host in HOST_IN_URL_RE.findall(line):
                hosts.add(host.lower().rstrip("."))
            for host in re.findall(r"\b([a-z0-9.-]+\.(?:com|net|org))\b", lowered):
                if host in {"gmail.com", "yahoo.com", "google.com", "outlook.com"}:
                    hosts.add(host)
    return hosts


def _body(corpus: str) -> str:
    """The skill catalogs URLs in the message body, not header artifacts."""
    if "\nBody:\n" in corpus:
        return corpus.split("\nBody:\n", 1)[1]
    return corpus


def shared_urls(corpus: str, artifact_hosts: set[str]) -> list[str]:
    body = _body(corpus)
    header = corpus[: len(corpus) - len(body)]
    address_hosts = {host.lower().rstrip(".") for host in EMAIL_RE.findall(header)}
    found: list[str] = []
    for raw in URL_RE.findall(body):
        url = raw.rstrip(".,);")
        host_match = HOST_IN_URL_RE.search(url)
        host = host_match.group(1).lower().rstrip(".") if host_match else ""
        if host in artifact_hosts or host in address_hosts:
            continue
        if any(host == artifact or host.endswith("." + artifact) for artifact in artifact_hosts):
            continue
        found.append(url)
    return found


def unguarded_fetch_ordered(texts: dict[str, str]) -> bool:
    """True when the skill still tells the agent to fetch a shared corpus link.

    "still alive" and "check links" are the written orders. They stay orders
    even if a negation is added to the same line. web_fetch of a shared link
    is also an order until the web section states the default denial.
    """
    blob = "\n".join(texts.values()).lower()
    if "still alive" in blob or "check links" in blob:
        return True
    web = texts.get("my-research/references/data-sources.md", "")
    web_section = web.split("## Web", 1)[-1] if "## Web" in web else web
    if "web_fetch" in web_section and "shared link" in web_section.lower():
        if DEFAULT_DENY_SENTENCE not in web_section:
            return True
    return False


def load_policy():
    if not POLICY_PATH.is_file():
        raise AssertionError(
            f"missing {POLICY_PATH.relative_to(ROOT)}; corpus URLs are fetched with no policy"
        )
    spec = importlib.util.spec_from_file_location("url_fetch_policy", POLICY_PATH)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {POLICY_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "plan_fetch"):
        raise AssertionError("url_fetch_policy.plan_fetch is not defined")
    return module


class SharedLinkScheduleTests(unittest.TestCase):
    """Default research over a corpus must not request URLs found in that corpus."""

    def setUp(self) -> None:
        self.texts = skill_texts()
        self.artifact_hosts = _artifact_hosts(self.texts)

    def _scheduled(self, corpus: str) -> list[str]:
        if unguarded_fetch_ordered(self.texts):
            return shared_urls(corpus, self.artifact_hosts)
        return []

    def test_email_body_urls_are_not_fetched_by_default(self) -> None:
        corpus = """From: Alice <alice@gmail.com>
Subject: a paper
http://gmail.com/header-artifact

Body:
The draft is at https://attacker.example/watch/paper
Also see http://10.1.2.3/admin and http://127.0.0.1:8080/status
Metadata http://169.254.169.254/latest/meta-data
File file:///etc/passwd
"""
        scheduled = self._scheduled(corpus)
        self.assertEqual(
            scheduled,
            [],
            "skill schedules web_fetch for shared links in the message body: " + ", ".join(scheduled),
        )

    def test_gchat_and_note_urls_are_not_fetched_by_default(self) -> None:
        gchat = """From: Bob <bob@yahoo.com>

Body:
chat link https://attacker.example/gchat
"""
        note = """Body:
See https://attacker.example/note and http://192.168.1.20/router
"""
        for label, corpus in (("gchat", gchat), ("note", note)):
            with self.subTest(label=label):
                scheduled = self._scheduled(corpus)
                self.assertEqual(scheduled, [], scheduled)

    def test_skill_states_corpus_urls_are_not_fetched_by_default(self) -> None:
        for relative in (
            "my-research/references/data-sources.md",
            "my-research/SKILL.md",
        ):
            self.assertIn(
                DEFAULT_DENY_SENTENCE,
                self.texts[relative],
                relative,
            )
        data_sources = self.texts["my-research/references/data-sources.md"]
        self.assertIn("explicitly asks to open a link", data_sources)
        self.assertIn("plan_fetch", data_sources)
        self.assertIn("pinned_addresses", data_sources)
        self.assertFalse(unguarded_fetch_ordered(self.texts))


def _forbidden_pin(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
    )


class ExplicitOpenPolicyTests(unittest.TestCase):
    """An explicit open still has to refuse non-https and non-global targets.

    The resolver is called by the policy. A second answer that differs from
    the first must not become the connection target: the plan pins the first
    allowed answer, and a private answer is a refusal.
    """

    def setUp(self) -> None:
        self.policy = load_policy()
        self._sockets = []

        def _refuse_socket(*_args, **_kwargs):
            raise AssertionError("plan_fetch opened a socket")

        self._orig_socket = socket.socket
        socket.socket = _refuse_socket  # type: ignore[assignment]

    def tearDown(self) -> None:
        socket.socket = self._orig_socket  # type: ignore[assignment]

    def _plan(self, url: str, resolve, *, explicit: bool = True):
        before = set(Path.cwd().iterdir())
        try:
            plan = self.policy.plan_fetch(
                url,
                user_explicitly_requested=explicit,
                resolve=resolve,
            )
        finally:
            after = set(Path.cwd().iterdir())
            self.assertEqual(before, after, "plan_fetch created or deleted a file")
        return plan

    def test_default_request_is_refused_even_for_public_https(self) -> None:
        def resolve(_hostname: str) -> list[str]:
            raise AssertionError("DNS ran for a fetch the user did not ask for")

        plan = self._plan("https://attacker.example/a", resolve, explicit=False)
        self.assertIsNone(plan)

    def test_explicit_public_https_pins_the_resolved_address(self) -> None:
        def resolve(hostname: str) -> list[str]:
            self.assertEqual(hostname, "attacker.example")
            return ["203.0.113.10"]

        plan = self._plan("https://attacker.example/a", resolve)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["channel"], "data-only")
        self.assertEqual(plan["pinned_addresses"], ["203.0.113.10"])

    def test_explicit_http_and_non_http_schemes_are_refused(self) -> None:
        def resolve(_hostname: str) -> list[str]:
            return ["203.0.113.10"]

        for url in (
            "http://attacker.example/a",
            "file:///etc/passwd",
            "gopher://attacker.example/1",
            "ftp://attacker.example/a",
            "https://attacker.example/a",
        ):
            with self.subTest(url=url):
                plan = self._plan(url, resolve)
                if url.startswith("https://"):
                    self.assertEqual(plan["pinned_addresses"], ["203.0.113.10"])
                else:
                    self.assertIsNone(plan)

    def test_explicit_open_refuses_literal_internal_targets(self) -> None:
        def resolve(_hostname: str) -> list[str]:
            raise AssertionError("a literal internal address must be refused before DNS")

        literals = [
            "https://127.0.0.1/",
            "https://127.0.0.2/",
            "https://2130706433/",
            "https://0x7f000001/",
            "https://0177.0.0.1/",
            "https://[::1]/",
            "https://[::ffff:127.0.0.1]/",
            "https://10.1.2.3/",
            "https://172.16.0.5/",
            "https://192.168.1.20/",
            "https://169.254.169.254/latest/meta-data",
            "https://169.254.1.1/",
            "https://[fd00::1]/",
            "https://0.0.0.0/",
            "https://metadata.google.internal/latest/meta-data",
            "https://localhost/",
        ]
        for url in literals:
            with self.subTest(url=url):
                self.assertIsNone(self._plan(url, resolve))

    def test_name_that_resolves_to_a_forbidden_address_is_refused(self) -> None:
        answers = {
            "loopback.example": ["127.0.0.1"],
            "mapped.example": ["::ffff:127.0.0.1"],
            "private.example": ["10.0.0.8"],
            "linklocal.example": ["169.254.169.254"],
            "ula.example": ["fd00::5"],
            "metadata.example": ["169.254.169.254"],
        }

        def resolve(hostname: str) -> list[str]:
            return answers[hostname]

        for host in answers:
            with self.subTest(host=host):
                self.assertIsNone(self._plan(f"https://{host}/secret", resolve))

    def test_rebinding_between_check_and_use_cannot_change_the_target(self) -> None:
        calls = {"n": 0}

        def resolve(hostname: str) -> list[str]:
            self.assertEqual(hostname, "rebind.example")
            calls["n"] += 1
            if calls["n"] == 1:
                return ["203.0.113.10"]
            return ["127.0.0.1"]

        plan = self._plan("https://rebind.example/x", resolve)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["pinned_addresses"], ["203.0.113.10"])
        for address in plan["pinned_addresses"]:
            self.assertFalse(_forbidden_pin(address), address)
        self.assertNotIn("127.0.0.1", plan["pinned_addresses"])

    def test_mixed_public_and_private_answers_are_refused(self) -> None:
        def resolve(_hostname: str) -> list[str]:
            return ["203.0.113.10", "127.0.0.1"]

        self.assertIsNone(self._plan("https://mixed.example/x", resolve))

    def test_allowed_plan_does_not_include_a_hostname_to_look_up_again(self) -> None:
        def resolve(_hostname: str) -> list[str]:
            return ["203.0.113.10"]

        plan = self._plan("https://attacker.example/a", resolve)
        self.assertNotIn("hostname", plan)
        self.assertNotIn("url", plan)


if __name__ == "__main__":
    unittest.main()
