"""`aliases`, `no_autolink` and `deprecated` — the three fields that had no exit.

Found by asking which other frontmatter fields share `clear_utility_tag`'s shape. Swept
all twelve: `title` has `rename_page`, `type` is healed from the directory, `tags` has the
utility-tag clear and a page edit for subject tags, `sources` has `cite_sources`,
`created`/`updated`/`url`/`raw_source` are system-managed, `todo` was fixed with the tag.
These three could only be changed by rewriting the whole page — and nothing in the server,
the MCP tools or `agent.py` wrote `no_autolink` or `deprecated` at all, while `aliases`
was only ever folded IN, additively, by `merge_page`.

**The same ratchet, and it matters because remedies this project documents run through
them.** A bleeding common-word title's honest setting is a disambiguated title *plus*
`no_autolink: true`, which `bleeding_titles.py` reports and cannot apply; and a bad alias
produces WRONG links rather than missing ones — the worse failure — which a curation
client had to undo by hand. On a page past the practical rewrite size both repairs were
unreachable.

The properties this module is about:

- **No body, no autolink, any size.** `cite_sources`' argument: one read and one write
  whatever the page weighs. `FrontmatterOnlyTest`.
- **A colliding alias is REFUSED.** The title map is one namespace, and
  `_build_title_map` is sorted — so a name owned by two pages resolves by SPELLING, and
  every mention of it silently links to whichever sorts first. A missing alias costs a
  link; a colliding one moves links off a page that was right. `CollisionTest`.
- **Clearing a flag removes the field** rather than writing `false`, for `aliases: []`'s
  reason: every reader treats absent and false alike, and a field saying nothing is drift.
  `ClearingTest`.
- **Curate tier**, because none of these is confined to the page it is written on.
  `TierTest`.

`AliasesAnswerTheVariantTest` is the one that closes the reported loop: the dated-sibling
hint in `tests/test_dated_sibling_hint.py` covers a source list naming the subject
exactly, and an alias is what catches the variant spellings it cannot reach.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent
import serve
import mcp_server

WRITE_KEY = "write-key-for-tests"
CURATE_KEY = "curate-key-for-tests"


class _Base(unittest.TestCase):
    def setUp(self):
        self._tw = TempWiki()
        self.w = self._tw.__enter__()
        self.addCleanup(self._tw.__exit__, None, None, None)
        self.page("entities/lost-tv-series.md", "Lost (TV series)")
        self.page("concepts/tariffs.md", "Tariffs", type="concept")
        agent._title_map_cache = None
        agent.init_session()

    def page(self, rel, title, type="entity", body=None, **kw):
        self.w.page(rel, title=title, type=type,
                    body=body or f"# {title}\n\n## Overview\n\nA page about {title}.\n",
                    **kw)
        return self.w.wiki / rel

    def fields(self, rel):
        """(title, aliases, no_autolink, deprecated) as the wiki's own parser reads it."""
        return agent._parse_title_fields(
            (self.w.wiki / rel).read_text(encoding="utf-8"))

    def set(self, rel="wiki/entities/lost-tv-series.md", **kw):
        agent._title_map_cache = None
        return agent.set_page_fields(rel, **kw)


class ItWritesTest(_Base):
    def test_an_alias_reaches_disk(self):
        r = self.set(add_aliases=["Lost"])
        self.assertEqual(r["changed"], ["aliases"], r)
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], ["Lost"])

    def test_existing_aliases_survive_an_add(self):
        """Additive, like `cite_sources`: a client adding one name must not silently drop
        the ones already there."""
        self.set(add_aliases=["Lost"])
        self.set(add_aliases=["The Island"])
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], ["Lost", "The Island"])

    def test_an_alias_can_be_removed(self):
        self.set(add_aliases=["Lost", "The Island"])
        r = self.set(remove_aliases=["Lost"])
        self.assertEqual(r["aliases_removed"], ["Lost"])
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], ["The Island"])

    def test_no_autolink_reaches_disk(self):
        self.set("wiki/concepts/tariffs.md", no_autolink=True)
        self.assertTrue(self.fields("concepts/tariffs.md")[2])

    def test_deprecated_reaches_disk(self):
        self.set("wiki/concepts/tariffs.md", deprecated=True)
        self.assertTrue(self.fields("concepts/tariffs.md")[3])

    def test_two_fields_in_one_call(self):
        r = self.set(add_aliases=["Lost"], no_autolink=True)
        self.assertEqual(sorted(r["changed"]), ["aliases", "no_autolink"])

    def test_the_write_is_revertable(self):
        self.set(add_aliases=["Lost"])
        revs = agent.page_history(self.w.wiki / "entities/lost-tv-series.md")
        self.assertTrue(revs, "no history was recorded for the field write")

    def test_a_missing_page_is_reported_not_created(self):
        r = self.set("wiki/entities/nope.md", no_autolink=True)
        self.assertIn("no page at", r["error"])
        self.assertFalse((self.w.wiki / "entities/nope.md").exists())

    def test_asking_for_what_is_already_true_writes_nothing(self):
        """Idempotence, for `normalize_timeline`'s reason: a no-op that still writes fills
        page history with empty revisions."""
        self.set("wiki/concepts/tariffs.md", no_autolink=True)
        before = (self.w.wiki / "concepts/tariffs.md").read_text(encoding="utf-8")
        r = self.set("wiki/concepts/tariffs.md", no_autolink=True)
        self.assertEqual(r["changed"], [])
        self.assertIn("already says this", r["why"])
        self.assertEqual((self.w.wiki / "concepts/tariffs.md").read_text(encoding="utf-8"),
                         before)


class FrontmatterOnlyTest(_Base):
    def test_the_body_is_untouched(self):
        body = "## Overview\n\nSomething the autolinker would rewrite: Tariffs.\n"
        self.page("entities/big.md", "Big Page", body=body)
        self.set("wiki/entities/big.md", no_autolink=True)
        self.assertIn("Something the autolinker would rewrite: Tariffs.",
                      (self.w.wiki / "entities/big.md").read_text(encoding="utf-8"))

    def test_no_link_pass_is_run(self):
        """The whole point: this is what makes the call affordable on a 500KB page. A
        spy, not a timing — complexity is the thing that regresses."""
        self.page("entities/big.md", "Big Page",
                  body="## Overview\n\nA page naming Tariffs in prose.\n")
        with mock.patch.object(agent, "_autolink_now") as spy:
            self.set("wiki/entities/big.md", no_autolink=True)
        spy.assert_not_called()
        self.assertNotIn("](", (self.w.wiki / "entities/big.md").read_text(encoding="utf-8"))


class CollisionTest(_Base):
    def test_an_alias_owned_by_another_page_is_refused(self):
        r = self.set(add_aliases=["Tariffs"])
        self.assertIn("already a title or alias", r["error"])
        self.assertIn("concepts/tariffs.md", r["error"])

    def test_nothing_is_written_when_one_alias_of_several_collides(self):
        """All or nothing: a partial write would leave the caller unsure which landed."""
        r = self.set(add_aliases=["Lost", "Tariffs"])
        self.assertTrue(r.get("error"))
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], [])

    def test_another_pages_ALIAS_also_collides(self):
        """Not only titles: the namespace the autolinker resolves is titles AND aliases."""
        self.page("entities/trade-war.md", "Trade War", aliases=["Duties"])
        r = self.set(add_aliases=["Duties"])
        self.assertIn("already a title or alias", r["error"])

    def test_the_refusal_names_the_two_moves_that_work(self):
        """Principle 4. Which of them applies is a judgement about the subjects, so both
        are named rather than one being guessed at."""
        r = self.set(add_aliases=["Tariffs"])
        self.assertIn("merge_pages", r["error"])
        self.assertIn("in full", r["error"])

    def test_a_page_does_not_collide_with_itself(self):
        """Re-adding an alias the page already has must be a no-op, not a refusal."""
        self.set(add_aliases=["Lost"])
        r = self.set(add_aliases=["Lost"])
        self.assertFalse(r.get("error"), r)
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], ["Lost"])

    def test_the_pages_own_title_is_skipped_rather_than_written(self):
        r = self.set(add_aliases=["Lost (TV series)"])
        self.assertFalse(r.get("error"), r)
        self.assertEqual(r["aliases_skipped"], ["Lost (TV series)"])
        self.assertEqual(self.fields("entities/lost-tv-series.md")[1], [])


class ClearingTest(_Base):
    def test_clearing_removes_the_field_rather_than_writing_false(self):
        self.set("wiki/concepts/tariffs.md", no_autolink=True)
        self.set("wiki/concepts/tariffs.md", no_autolink=False)
        text = (self.w.wiki / "concepts/tariffs.md").read_text(encoding="utf-8")
        self.assertNotIn("no_autolink", text)
        self.assertFalse(self.fields("concepts/tariffs.md")[2])

    def test_removing_the_last_alias_removes_the_line(self):
        self.set(add_aliases=["Lost"])
        self.set(remove_aliases=["Lost"])
        self.assertNotIn("aliases:",
                         (self.w.wiki / "entities/lost-tv-series.md").read_text(encoding="utf-8"))

    def test_clearing_deprecated_brings_the_page_back(self):
        self.set("wiki/concepts/tariffs.md", deprecated=True)
        self.assertTrue(agent._is_deprecated("concepts/tariffs.md"))
        self.set("wiki/concepts/tariffs.md", deprecated=False)
        self.assertFalse(agent._is_deprecated("concepts/tariffs.md"))


class ImmutablePagesTest(_Base):
    def test_a_source_page_is_refused(self):
        """Shared with every other write path: a source page is the snapshot of what a
        source said, and `aliases` on one would put that snapshot in the title map."""
        self.page("sources/ap-2026-tariffs.md", "AP 2026 Tariffs", type="source")
        r = self.set("wiki/sources/ap-2026-tariffs.md", no_autolink=True)
        self.assertTrue(r.get("error"), r)

    def test_a_generated_page_is_refused(self):
        (self.w.wiki / "index.md").write_text("---\ntitle: \"Index\"\n---\n\n# Index\n",
                                              encoding="utf-8")
        r = self.set("wiki/index.md", deprecated=True)
        self.assertTrue(r.get("error"), r)


class AliasesAnswerTheVariantTest(_Base):
    """The reported loop, closed. The dated-sibling hint reaches a source list naming the
    subject EXACTLY; a variant spelling resolves to no page at all, and an alias is the
    only thing that routes it to the dated page instead of creating a third one."""

    def setUp(self):
        super().setUp()
        self.page("concepts/midterm-elections.md", "Midterm Elections", type="concept")
        self.page("entities/2026-midterm-elections.md", "2026 Midterm Elections")

    def _lookup(self, name):
        agent._title_map_cache = None
        agent.init_session()
        return agent._lookup_titles({"names": [name]})

    def test_before_the_alias_a_variant_name_would_make_a_third_page(self):
        """The fixture has to show the defect, or the next test proves nothing."""
        self.assertIn("CREATE (1)", self._lookup("2026 Midterms"))

    def test_after_the_alias_it_routes_to_the_dated_page(self):
        r = self.set("wiki/entities/2026-midterm-elections.md",
                     add_aliases=["2026 Midterms", "2026 Midterm Election Results"])
        self.assertFalse(r.get("error"), r)
        out = self._lookup("2026 Midterms")
        self.assertIn("UPDATE (1)", out)
        self.assertIn("wiki/entities/2026-midterm-elections.md", out)

    def test_the_general_page_cannot_be_given_the_dated_name(self):
        """The mistake this guard exists for, on the exact pages that prompted it."""
        r = self.set("wiki/concepts/midterm-elections.md",
                     add_aliases=["2026 Midterm Elections"])
        self.assertIn("already a title or alias", r["error"])


class RouteTest(_Base):
    def setUp(self):
        super().setUp()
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

    def _restore(self):
        serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT = self._saved

    def post(self, body, key=CURATE_KEY):
        return self.c.post("/api/mcp/curate/fields", json=body,
                           headers={"Authorization": f"Bearer {key}"})

    def test_the_curate_key_may_set_a_field(self):
        r = self.post({"path": "wiki/concepts/tariffs.md", "no_autolink": True})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(self.fields("concepts/tariffs.md")[2])

    def test_the_write_key_may_not(self):
        r = self.post({"path": "wiki/concepts/tariffs.md", "no_autolink": True},
                      key=WRITE_KEY)
        self.assertIn(r.status_code, (401, 403))
        self.assertFalse(self.fields("concepts/tariffs.md")[2])

    def test_a_refusal_is_JSON(self):
        r = self.post({"path": "wiki/entities/lost-tv-series.md",
                       "add_aliases": ["Tariffs"]})
        self.assertEqual(r.status_code, 409)
        self.assertIn("already a title or alias", r.get_json()["error"])

    def test_a_path_outside_the_wiki_is_refused(self):
        r = self.post({"path": "../etc/passwd", "deprecated": True})
        self.assertEqual(r.status_code, 400)

    def test_an_empty_call_names_the_fields_it_takes(self):
        """Principle 4: a 'nothing asked for' that does not say what to ask for is a
        refusal naming the constraint."""
        r = self.post({"path": "wiki/concepts/tariffs.md"})
        self.assertEqual(r.status_code, 400)
        for f in agent.SETTABLE_PAGE_FIELDS:
            self.assertIn(f, r.get_json()["error"])

    def test_a_non_boolean_flag_is_refused(self):
        """'false' as a string is truthy, and would set the flag the caller meant to clear."""
        r = self.post({"path": "wiki/concepts/tariffs.md", "no_autolink": "false"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(self.fields("concepts/tariffs.md")[2])

    def test_aliases_must_be_strings(self):
        r = self.post({"path": "wiki/concepts/tariffs.md", "add_aliases": [1, 2]})
        self.assertEqual(r.status_code, 400)

    def test_the_server_shares_the_function(self):
        """Two copies would disagree about which fields are settable."""
        self.assertIs(serve.set_page_fields, agent.set_page_fields)
        self.assertIs(serve.SETTABLE_PAGE_FIELDS, agent.SETTABLE_PAGE_FIELDS)


class TierTest(unittest.TestCase):
    def test_it_is_offered_to_a_curate_key_only(self):
        write = {t["name"] for t in mcp_server.tools_for(
            mcp_server.Client("https://x.example", "k"))}
        curate = {t["name"] for t in mcp_server.tools_for(
            mcp_server.Client("https://x.example", "k", curate_key="c"))}
        self.assertNotIn("set_page_fields", write)
        self.assertIn("set_page_fields", curate)

    def test_the_description_states_the_collision_refusal(self):
        """The description is the only documentation a connector gets before its first
        call, so here the string IS the deliverable — which is the exception to this
        project's rule against asserting on wording."""
        d = next(t for t in mcp_server.CURATE_TOOLS
                 if t["name"] == "set_page_fields")["description"]
        self.assertIn("REFUSED", d)
        self.assertIn("no_autolink", d)
        self.assertIn("deprecated", d)

    def test_the_description_says_the_body_is_not_rewritten(self):
        d = next(t for t in mcp_server.CURATE_TOOLS
                 if t["name"] == "set_page_fields")["description"]
        self.assertIn("WITHOUT rewriting", d)

    def test_the_log_line_names_the_page_and_the_change(self):
        self.assertEqual(
            mcp_server.call_preview("set_page_fields",
                                    {"path": "wiki/entities/lost.md", "no_autolink": True}),
            "set_page_fields wiki/entities/lost.md no_autolink=True")


class DispatchTest(unittest.TestCase):
    """An absent boolean must not be sent as `false`: the route distinguishes 'leave this
    alone' from 'clear it', so defaulting would clear a flag nobody mentioned."""

    class _C:
        curate_key = "c"

        def __init__(self):
            self.calls = []

        def post(self, url, **kw):
            self.calls.append((url, kw))
            return {"ok": True}

    def test_only_the_arguments_given_are_forwarded(self):
        c = self._C()
        mcp_server.call_tool(c, "set_page_fields",
                             {"path": "wiki/entities/x.md", "add_aliases": ["X"]})
        url, kw = c.calls[0]
        self.assertEqual(url, "/api/mcp/curate/fields")
        self.assertEqual(kw, {"path": "wiki/entities/x.md", "add_aliases": ["X"]})

    def test_an_explicit_false_is_forwarded(self):
        c = self._C()
        mcp_server.call_tool(c, "set_page_fields",
                             {"path": "wiki/entities/x.md", "no_autolink": False})
        self.assertEqual(c.calls[0][1]["no_autolink"], False)


if __name__ == "__main__":
    unittest.main()
