"""Signing off a page a merge marked `_todo`, without rewriting it.

`merge_page --carry` sets `_todo` and a visible marker line, and that is justified here as
*"a declared, listable, temporary state"* — but temporary means there is an exit, and there
was none at the sizes where a carried merge actually lands. Reported by a curation client
that had finished the work and could not record it:

    6 pages still carry the _todo tag even though their text is clean: Tariffs (51k),
    Midterm Elections (61k), Trade War (40k), Data Centers (36k)… On the other 16, I
    cleared the tag by rewriting the whole page. These six are too big for that, and the
    server can only change the tag through a whole-page rewrite.

**The ratchet shape again, in the metadata.** A 61,000-character page's exit was a
61,000-character write, whose autolink pass is precisely what `cite_sources` exists to
avoid — so the biggest pages kept the tag for ever and the listing the tag exists to
produce filled with pages already done.

Two properties this module is really about, and both are asymmetries:

- **Utility tags only.** A subject tag is content — removing one is a page edit, the same
  argument that makes `cite_sources` additive. A utility tag is machinery a TOOL set, so a
  tool may clear it. `UtilityTagsOnlyTest`.
- **Refused while the body marker remains**, because the tag is how these pages are FOUND.
  Clearing it with the `**TODO — merged from …**` line still in the prose makes the page
  unlistable while the damage is still visible — strictly worse than the state being fixed.
  `MarkerGuardTest`.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))
import agent
import serve
import mcp_server

WRITE_KEY = "write-key-for-tests"
CURATE_KEY = "curate-key-for-tests"
MARKER = "**TODO — merged from concepts/tariff.md, fold into the summary above:**"


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self._saved = (serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT)
        serve.WIKI_DIR = self.w.wiki
        serve.REPO_ROOT = agent.REPO_ROOT = self.w.root
        self.addCleanup(self._restore)
        serve.app.config["TESTING"] = True
        self.c = serve.app.test_client()
        self._keys = {"mcp_key": WRITE_KEY, "curate_key": CURATE_KEY}
        _p = mock.patch.object(serve, "_api_key", lambda n: self._keys.get(n, ""))
        _p.start()
        self.addCleanup(_p.stop)
        self.page("entities/tariffs.md", tags=["trade", "_todo"])

    def _restore(self):
        serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT = self._saved

    def page(self, rel, body="## Overview\n\nTariffs are a tax on imports.\n", **kw):
        kw.setdefault("title", "Tariffs")
        kw.setdefault("type", "entity")
        self.w.page(rel, body=body, **kw)
        return self.w.wiki / rel

    def tags_of(self, rel):
        for line in (self.w.wiki / rel).read_text(encoding="utf-8").splitlines():
            if line.startswith("tags:"):
                return agent.parse_tags_line(line)
        return []


class ItClearsTest(_Base):
    def test_the_tag_is_gone_from_disk(self):
        r = agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertTrue(r["cleared"], r)
        self.assertEqual(self.tags_of("entities/tariffs.md"), ["trade"])

    def test_the_other_tags_survive(self):
        """Clearing one tag must not be a tags: line rewritten from scratch."""
        agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertIn("trade", self.tags_of("entities/tariffs.md"))

    def test_todo_is_the_default(self):
        r = agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertEqual(r["tag"], "_todo")

    def test_the_body_is_not_touched(self):
        """The whole point: no whole-page write, so no autolink over a 61k page."""
        before = (self.w.wiki / "entities/tariffs.md").read_text(encoding="utf-8")
        body_before = before.split("---", 2)[2]
        agent.clear_utility_tag("wiki/entities/tariffs.md")
        after = (self.w.wiki / "entities/tariffs.md").read_text(encoding="utf-8")
        self.assertEqual(after.split("---", 2)[2], body_before)

    def test_it_does_not_autolink(self):
        """A sibling page exists whose title appears in the body; a whole-page write would
        link it. Nothing here may."""
        self.page("concepts/imports.md", title="Imports", type="concept",
                  body="## Definition\n\nGoods bought in.\n")
        agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertNotIn("](", (self.w.wiki / "entities/tariffs.md").read_text(
            encoding="utf-8"))

    def test_the_write_is_revertable(self):
        r = agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertIn("/history", r["revert"])
        hist = agent.page_history(self.w.wiki / "entities/tariffs.md")
        self.assertTrue(hist, "no revision was recorded for the tag write")

    def test_a_page_without_the_tag_is_not_rewritten(self):
        """Idempotence: a second call must not write an empty revision, for the reason
        `normalize_timeline` must not."""
        agent.clear_utility_tag("wiki/entities/tariffs.md")
        p = self.w.wiki / "entities/tariffs.md"
        mtime = p.stat().st_mtime_ns
        r = agent.clear_utility_tag("wiki/entities/tariffs.md")
        self.assertFalse(r["cleared"])
        self.assertIn("does not carry", r["why"])
        self.assertEqual(p.stat().st_mtime_ns, mtime)

    def test_a_missing_page_is_reported(self):
        r = agent.clear_utility_tag("wiki/entities/nope.md")
        self.assertIn("no page at", r["error"])


class UtilityTagsOnlyTest(_Base):
    """A subject tag says what the page is about, so removing one is a page edit."""

    def test_a_subject_tag_is_refused(self):
        r = agent.clear_utility_tag("wiki/entities/tariffs.md", "trade")
        self.assertIn("error", r)
        self.assertEqual(self.tags_of("entities/tariffs.md"), ["trade", "_todo"])

    def test_the_refusal_names_the_call_that_works(self):
        r = agent.clear_utility_tag("wiki/entities/tariffs.md", "trade")
        self.assertIn("write_page", r["error"])

    def test_any_underscore_tag_is_clearable_the_day_it_is_named(self):
        """The namespace is the point: the next utility tag costs a name and no code."""
        self.page("entities/other.md", title="Other", tags=["_review"])
        r = agent.clear_utility_tag("wiki/entities/other.md", "_review")
        self.assertTrue(r["cleared"], r)
        self.assertEqual(self.tags_of("entities/other.md"), [])

    def test_a_backticked_tag_is_still_recognised(self):
        """`norm_tag`'s whole reason: the model renders a tag name as code."""
        r = agent.clear_utility_tag("wiki/entities/tariffs.md", "`_todo`")
        self.assertTrue(r["cleared"], r)

    def test_an_immutable_page_is_refused(self):
        self.page("sources/x-2026-y.md", title="A Source 2026", type="source",
                  body="## Summary\n\nx\n", tags=["_todo"])
        r = agent.clear_utility_tag("wiki/sources/x-2026-y.md")
        self.assertIn("immutable", r["error"])
        self.assertIn("_todo", self.tags_of("sources/x-2026-y.md"))


class MarkerGuardTest(_Base):
    """The tag is how these pages are found, so it may not outlive the marker."""

    def setUp(self):
        super().setUp()
        self.page("entities/midterms.md", title="Midterm Elections", tags=["_todo"],
                  body=f"## Overview\n\nA summary.\n\n{MARKER}\n\nCarried text.\n")

    def test_clearing_is_refused_while_the_marker_is_in_the_body(self):
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertIn("error", r)
        self.assertFalse(r["cleared"])

    def test_the_tag_is_still_on_disk_after_the_refusal(self):
        agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertIn("_todo", self.tags_of("entities/midterms.md"))

    def test_the_refusal_quotes_the_marker_and_names_replace_passage(self):
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertIn(MARKER, r["error"])
        self.assertIn("replace_passage", r["error"])

    def test_following_the_refusal_succeeds(self):
        """Where a refusal names a call, following it and asserting it works is the only
        version of the assertion that proves the move is reachable."""
        p = self.w.wiki / "entities/midterms.md"
        text = p.read_text(encoding="utf-8")
        agent._atomic_write(p, text.replace(f"{MARKER}\n\nCarried text.\n", ""))
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertTrue(r["cleared"], r)

    def test_a_page_whose_prose_merely_says_TODO_is_not_refused(self):
        """Not crying wolf: the guard is the carried-summary marker, not the word."""
        self.page("entities/plain.md", title="Plain", tags=["_todo"],
                  body="## Overview\n\nA TODO list was published. See **TODO** items.\n")
        r = agent.clear_utility_tag("wiki/entities/plain.md")
        self.assertTrue(r["cleared"], r)


class BothMarkersTest(_Base):
    """`--carry` writes TWO markers, and clearing one of them is half a fix.

    Found by asking which OTHER fields have this shape rather than by a report: the tag and
    the `todo:` field are written by the same block, and this project's documented way to
    list these pages is `grep -rl '^todo:'` — so dropping the tag alone leaves the page on
    that list for ever. The same still-listed / unlistable split the body-marker guard
    exists to prevent, one field along.
    """

    def carried(self, rel="entities/midterms.md", todo=agent._CARRY_TODO_FM):
        p = self.page(rel, title="Midterm Elections", tags=["trade", "_todo"])
        agent._atomic_write(p, agent._set_fm_field(
            p.read_text(encoding="utf-8"), "todo", f'todo: "{todo}"'))
        return p

    def frontmatter(self, rel="entities/midterms.md"):
        return (self.w.wiki / rel).read_text(encoding="utf-8").split("---")[1]

    def test_the_todo_field_goes_with_the_tag(self):
        self.carried()
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertTrue(r["cleared"], r)
        self.assertNotIn("todo:", self.frontmatter())

    def test_the_result_says_the_field_was_cleared(self):
        self.carried()
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertEqual(r.get("todo_cleared"), agent._CARRY_TODO_FM)

    def test_the_page_leaves_the_grep_listing(self):
        """The actual property: `grep -rl '^todo:'` is how these pages are found."""
        self.carried()
        agent.clear_utility_tag("wiki/entities/midterms.md")
        text = (self.w.wiki / "entities/midterms.md").read_text(encoding="utf-8")
        self.assertFalse([l for l in text.splitlines() if l.startswith("todo:")])

    def test_a_hand_written_todo_is_kept(self):
        """Deleting a person's note while signing off a tool's is how a metadata edit
        loses work, so a value this tool did not write survives."""
        self.carried(todo="fix the 2024 dates")
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertTrue(r["cleared"], r)
        self.assertIn("todo:", self.frontmatter())
        self.assertEqual(r.get("todo_kept"), "fix the 2024 dates")

    def test_a_kept_todo_is_reported_not_silent(self):
        """A field left behind that nothing mentions is the half-fix again."""
        self.carried(todo="fix the 2024 dates")
        r = agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertIn("grep", r["note"])

    def test_the_tag_is_still_cleared_when_the_field_is_kept(self):
        self.carried(todo="fix the 2024 dates")
        agent.clear_utility_tag("wiki/entities/midterms.md")
        self.assertEqual(self.tags_of("entities/midterms.md"), ["trade"])

    def test_a_todo_in_the_BODY_is_prose_and_is_never_touched(self):
        """`_drop_fm_field` is scoped to the frontmatter block: deleting a line out of
        someone's text is not what a metadata edit may do."""
        self.page("entities/prose.md", title="Prose", tags=["_todo"],
                  body="## Overview\n\ntodo: this word appears in the text.\n")
        agent.clear_utility_tag("wiki/entities/prose.md")
        self.assertIn("todo: this word appears",
                      (self.w.wiki / "entities/prose.md").read_text(encoding="utf-8"))

    def test_another_utility_tag_does_not_touch_the_todo_field(self):
        """Only `_todo` owns that field; clearing `_review` must leave it alone."""
        p = self.page("entities/rev.md", title="Rev", tags=["_review", "_todo"])
        agent._atomic_write(p, agent._set_fm_field(
            p.read_text(encoding="utf-8"), "todo", f'todo: "{agent._CARRY_TODO_FM}"'))
        agent.clear_utility_tag("wiki/entities/rev.md", "_review")
        self.assertIn("todo:", self.frontmatter("entities/rev.md"))


class RouteTest(_Base):
    def post(self, path="wiki/entities/tariffs.md", key=WRITE_KEY, **extra):
        body = {"path": path}
        body.update(extra)
        return self.c.post("/api/mcp/clear-tag", json=body,
                           headers={"Authorization": f"Bearer {key}"})

    def test_the_write_key_may_clear(self):
        """Touches ONE page and is revertable from that page's history — the write tier's
        own test, the same place cite_sources sits."""
        r = self.post()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.tags_of("entities/tariffs.md"), ["trade"])

    def test_no_key_is_refused(self):
        self.assertIn(self.post(key="wrong").status_code, (401, 403))
        self.assertIn("_todo", self.tags_of("entities/tariffs.md"))

    def test_a_path_outside_the_wiki_is_refused(self):
        self.assertEqual(self.post(path="../../etc/passwd").status_code, 400)

    def test_a_refusal_answers_400_with_json(self):
        r = self.post(tag="trade")
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())

    def test_a_non_string_tag_is_refused(self):
        self.assertEqual(self.post(tag=["_todo"]).status_code, 400)

    def test_serve_shares_the_function(self):
        self.assertIs(serve.clear_utility_tag, agent.clear_utility_tag)


class ToolTierTest(_Base):
    def test_it_is_in_the_write_tier(self):
        names = [t["name"] for t in mcp_server.tools_for(
            type("C", (), {"curate_key": ""})())]
        self.assertIn("clear_utility_tag", names)

    def test_the_dispatch_reaches_the_route(self):
        calls = []

        class C:
            curate_key = ""

            # `url`, not `path`: the route URL is positional and `path=` is also a
            # kwarg, so naming it `path` makes the real call a TypeError in the stub alone.
            def post(self, url, **kw):
                calls.append((url, kw))
                return {"ok": True, "cleared": True}

        mcp_server.call_tool(C(), "clear_utility_tag",
                             {"path": "wiki/entities/tariffs.md", "tag": "_todo"})
        self.assertEqual(calls[0][0], "/api/mcp/clear-tag")
        self.assertEqual(calls[0][1]["tag"], "_todo")

    def test_the_description_states_the_marker_refusal(self):
        """The description is the only documentation a connector gets before its first
        call, so here the string IS the deliverable."""
        d = [t for t in mcp_server.TOOLS if t["name"] == "clear_utility_tag"][0]
        self.assertIn("replace_passage", d["description"])
        self.assertIn("_todo", d["description"])

    def test_the_log_line_names_the_tag(self):
        self.assertIn("tag=_todo", mcp_server.call_preview(
            "clear_utility_tag", {"path": "wiki/entities/tariffs.md", "tag": "_todo"}))


if __name__ == "__main__":
    unittest.main()
