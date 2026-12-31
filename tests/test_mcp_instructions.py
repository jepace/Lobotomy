"""What an MCP client is told before it calls anything.

**The gap this closes is one CLAUDE.md states as a rule and this server broke.** The
ingest agent gets the whole of `LOBOTOMY.md` prepended on every round; a connector got
eight tool descriptions and learned every invariant by REFUSAL — against the project's own
rule that *"a guard added in code needs a matching line in LOBOTOMY.md. Discovering a rule
by refusal costs a round; reading it in the schema costs nothing."*

Over MCP a round is milliseconds rather than the ~60s it costs at `max_rpm: 1`, so this is
cheaper rather than free. What makes it worth sending anyway is the two rules a client
would otherwise satisfy by writing something **wrong that nothing refuses**: a hand-written
markdown link (stripped later, so the client sees success) and a hand-written `## Sources`
(overwritten from frontmatter). Those are not round-trip costs, they are silently discarded
work.

The assertions here are deliberately about PROPERTIES rather than prose, because this is a
documentation string and a test pinned to its wording would fail on every improvement to
it. What is pinned: the field exists at all, it is tier-scoped the way `tools_for` is, it
names each read-only page class, and it stays short — it is prepended to the client's
context every session whether or not it is needed.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import mcp_server


class _Write:
    curate_key = ""


class _Curate:
    curate_key = "ck"


def _init(client, version="2025-06-18"):
    return mcp_server.handle_message(
        client, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": version}})["result"]


class TheFieldTest(unittest.TestCase):
    def test_initialize_carries_instructions(self):
        """The protocol's own slot for server documentation, and the only one a connector
        reads before its first tool call."""
        r = _init(_Write())
        self.assertIn("instructions", r)
        self.assertTrue(r["instructions"].strip())

    def test_the_other_initialize_fields_are_unchanged(self):
        """Adding a field must not disturb the handshake: a client that cannot negotiate a
        protocol version gets no tools at all."""
        r = _init(_Write(), "2025-03-26")
        self.assertEqual(r["protocolVersion"], "2025-03-26")
        self.assertEqual(r["capabilities"], {"tools": {}})
        self.assertEqual(r["serverInfo"]["name"], "lobotomy")


class TheTierTest(unittest.TestCase):
    """It is scoped by credential for `tools_for`'s reason: describing a tool the key
    cannot call is worse than silence, because the model spends a call discovering the
    refusal and the refusal names no move it can make."""

    def test_a_write_client_is_not_told_about_the_curation_tools(self):
        text = _init(_Write())["instructions"]
        for name in ("merge_pages", "rename_page", "find_duplicate_pages"):
            self.assertNotIn(name, text)

    def test_a_curate_client_is(self):
        text = _init(_Curate())["instructions"]
        for name in ("merge_pages", "rename_page", "find_duplicate_pages"):
            self.assertIn(name, text)

    def test_the_curate_text_is_additive(self):
        """Not a different document — a client losing the base rules by gaining privilege
        is the shape of bug this tiering invites.

        Compared on the shared PROSE rather than by literal containment of the whole
        string: the version stamp is per tier (it names how many tools this credential is
        offered), so the two prologues differ in their first line while the property this
        test exists for — the curate client keeps every base rule — is untouched.
        """
        write, curate = (_init(_Write())["instructions"],
                         _init(_Curate())["instructions"])
        self.assertIn(mcp_server.INSTRUCTIONS.strip(), write)
        self.assertIn(mcp_server.INSTRUCTIONS.strip(), curate)

    def test_it_reports_the_defaults_of_the_destructive_call(self):
        """merge_pages is the only destructive operation here and the only route that
        defaults to dry_run. A client that does not know that is one that deletes a page
        it meant to preview."""
        text = _init(_Curate())["instructions"]
        self.assertIn("dry_run", text)
        self.assertIn("deletes a page", text)


class WhatItHasToSayTest(unittest.TestCase):
    """Properties, not wording. Each of these is a guard the client would otherwise meet
    as a refusal, or — worse — satisfy by writing something that is quietly discarded."""

    def setUp(self):
        self.text = _init(_Curate())["instructions"]

    def test_it_names_every_read_only_page_class(self):
        """All three refuse a write through `immutable_page_reason`, and the client cannot
        infer any of them from the tool list."""
        for frag in ("wiki/sources/", "wiki/index.md", "wiki/log.md"):
            self.assertIn(frag, self.text)

    def test_it_says_not_to_write_links(self):
        """The one rule whose violation is NOT refused: a hand-written link is stripped by
        the autolinker later, so the client sees the write succeed."""
        low = self.text.lower()
        self.assertIn("link", low)
        self.assertIn("autolink", low)

    def test_it_says_the_sources_section_is_generated(self):
        """The other silently-discarded one — written from frontmatter on every pass."""
        self.assertIn("## Sources", self.text)

    def test_it_states_the_heading_rules_including_the_reversal(self):
        """A leading year is a NAMED EVENT and allowed; a trailing one is a qualifier and
        is absorbed. Both halves, because the reversal is recent and a client reasoning
        from 'no dates in headings' picks the worse name."""
        self.assertIn("(2026)", self.text)
        self.assertIn("2026 Midterm Elections", self.text)

    def test_it_steers_to_replace_passage(self):
        """`write_page` re-emits the whole page, which a client has to actually emit."""
        self.assertIn("replace_passage", self.text)

    def test_it_says_page_report_is_where_to_start(self):
        self.assertIn("page_report", self.text)

    def test_it_says_writes_are_revertable(self):
        """The thing that makes a directed cleanup safe to attempt at all."""
        self.assertIn("history", self.text)


class ItStaysShortTest(unittest.TestCase):
    """It is sent on every session whether or not it is needed, so length is a real cost.

    The bound is generous and the point is the DIRECTION: this is orientation, not the
    schema. `LOBOTOMY.md` is ~56KB and is the ingest agent's operating document — a
    curation client is editing pages that exist, not deciding how to fold in a source. If
    this needs to grow past the bound, the answer is an MCP resource the client can fetch
    on demand, not a longer prologue.
    """

    def test_the_base_text_is_a_page_not_a_schema(self):
        n = len(mcp_server.INSTRUCTIONS)
        self.assertLess(n, 4000, f"instructions are {n} chars — expose LOBOTOMY.md as a "
                                 f"resource instead of lengthening the prologue")

    def test_the_curate_addendum_is_a_paragraph(self):
        self.assertLess(len(mcp_server.CURATE_INSTRUCTIONS), 1200)

    def test_it_is_not_the_schema(self):
        """A copy of LOBOTOMY.md here would be a second place for those rules to drift,
        which is this project's most-repeated bug."""
        schema = (Path(__file__).resolve().parent.parent / "LOBOTOMY.md")
        self.assertLess(len(mcp_server.INSTRUCTIONS),
                        len(schema.read_text(encoding="utf-8")) // 4)


if __name__ == "__main__":
    unittest.main()
