"""Paging and filtering the duplicate report — reaching the plural groups at all.

Reported by a cleanup client that had the fold it needed and could not see its output:

    Next is the singular/plural merges. I can't start them yet, because of how the
    duplicate finder reports results: it shows only the first 15 groups, and the plural
    pairs sort after all the exact matches. Last time there were 145 groups in total, so
    the plural ones are all below the cutoff.

**Both halves of that were working as designed, which is what made it invisible.** The cap
is honest — the reply says `145 group(s)` and `(showing 15)`, so nothing claimed to be
complete — and the sort puts `exact` first deliberately, because *"a reader who meets a
doubtful plural pair at the top trusts the whole report less"*. Put together on a report
of any size, those two correct decisions placed every `plural` group past the window with
no way to step over it: the singular/plural fold was added so those pairs could be worked
through, and the report could not show them.

The fixture therefore has to reproduce the SHAPE, not just the rule: more exact groups
than fit on one page, with the plural pairs behind them. A fixture with three groups
proves the filter works and says nothing about the bug.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import harness
import agent
import serve
import mcp_server


class _Base(unittest.TestCase):
    #: Comfortably more than `_MCP_MAX_FINDINGS` (15), so the first page cannot reach the
    #: plural groups however they sort.
    EXACT_GROUPS = 22

    def setUp(self):
        self.w = harness.TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self._saved = (serve.RAW_DIR, serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT)
        serve.RAW_DIR, serve.WIKI_DIR = self.w.raw, self.w.wiki
        serve.REPO_ROOT = agent.REPO_ROOT = self.w.root

        def _restore():
            (serve.RAW_DIR, serve.WIKI_DIR, serve.REPO_ROOT,
             agent.REPO_ROOT) = self._saved
        self.addCleanup(_restore)

        # Exact collisions: "Widget Supply Company" / "Widget Supply Co." normalise alike.
        for i in range(self.EXACT_GROUPS):
            for n, suffix in enumerate(("Company", "Co.")):
                self._page(f"entities/exact-{i}-{n}.md", f"Sprocket{i} Supply {suffix}")
        # Plural pairs: invisible to the exact key, found only by _singular_title_key.
        for i in range(4):
            self._page(f"entities/plural-{i}-s.md", f"Gadget{i}")
            self._page(f"entities/plural-{i}-p.md", f"Gadget{i}s")

        self._cfg = serve.cfg_get
        serve.cfg_get = lambda s, k, d=None: (
            "secret-mcp" if (s, k) == ("api", "mcp_key") else self._cfg(s, k, d))
        self.addCleanup(lambda: setattr(serve, "cfg_get", self._cfg))
        self._gs = serve.get_settings
        serve.get_settings = lambda: {}
        self.addCleanup(lambda: setattr(serve, "get_settings", self._gs))
        self.c = serve.app.test_client()

    def _page(self, rel, title):
        p = self.w.wiki / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\ntitle: {title}\ntype: entity\ncreated: 2026-01-01\n---\n\n"
                     f"# {title}\n\n## Overview\nA thing that exists.\n", encoding="utf-8")

    def _get(self, **params):
        r = self.c.get("/api/mcp/duplicates", query_string=params,
                       headers={"Authorization": "Bearer secret-mcp"})
        return r, r.get_json()


class TheReportedBugTest(_Base):
    """The condition as reported, and that it is now reachable."""

    def test_the_fixture_reproduces_the_condition(self):
        """Without this every other assertion here could pass over a report small enough
        to have had no bug — the fixture fault this project has recorded five times."""
        groups = agent.duplicate_page_groups()
        kinds = [g["match"] for g in groups]
        self.assertGreater(len(groups), serve._MCP_MAX_FINDINGS,
                           "fixture is smaller than one page, so nothing is cut off")
        self.assertIn("plural", kinds, "fixture has no plural groups to be hidden")
        first_page = kinds[:serve._MCP_MAX_FINDINGS]
        self.assertNotIn("plural", first_page,
                         "fixture's plural groups are NOT behind the cutoff, so this "
                         "module is not testing the reported bug")

    def test_the_unfiltered_first_page_still_cannot_show_them(self):
        """The sort is deliberate and is not what changed."""
        _, j = self._get()
        self.assertEqual({g["match"] for g in j["groups"]}, {"exact"})

    def test_match_plural_reaches_them_directly(self):
        r, j = self._get(match="plural")
        self.assertEqual(r.status_code, 200, j)
        self.assertTrue(j["groups"], "no plural groups returned")
        self.assertEqual({g["match"] for g in j["groups"]}, {"plural"})

    def test_offset_reaches_them_too(self):
        """The other half of what was asked for: a caller that wants the whole report in
        order rather than one class of it."""
        seen = set()
        offset, guard = 0, 0
        while guard < 50:
            guard += 1
            _, j = self._get(offset=offset)
            if not j["groups"]:
                break
            seen.update(g["match"] for g in j["groups"])
            offset += len(j["groups"])
        self.assertIn("plural", seen)


class PagingContractTest(_Base):
    """What a pager needs in order to terminate, and to know where it is."""

    def test_groups_total_counts_the_MATCHING_groups(self):
        """Getting this backwards makes paging unable to terminate: a caller stepping
        offset through a filtered view has to be told how long THAT view is."""
        _, j = self._get(match="plural")
        self.assertEqual(j["groups_total"],
                         sum(1 for g in agent.duplicate_page_groups()
                             if g["match"] == "plural"))

    def test_groups_scanned_keeps_the_whole_reports_size_in_view(self):
        _, j = self._get(match="plural")
        self.assertEqual(j["groups_scanned"], len(agent.duplicate_page_groups()))
        self.assertGreater(j["groups_scanned"], j["groups_total"])

    def test_paging_covers_every_group_exactly_once(self):
        """The oracle: the pages walked in sequence must reconstruct the unfiltered
        report, in order, with nothing repeated and nothing skipped."""
        walked, offset, guard = [], 0, 0
        while guard < 100:
            guard += 1
            _, j = self._get(offset=offset, limit=7)
            if not j["groups"]:
                break
            walked.extend(j["groups"])
            offset += len(j["groups"])
        expected = agent.duplicate_page_groups()
        self.assertEqual([g["key"] for g in walked], [g["key"] for g in expected])
        self.assertEqual([g["match"] for g in walked], [g["match"] for g in expected])

    def test_an_offset_past_the_end_is_an_empty_page_not_an_error(self):
        """That is how a pager knows it is done."""
        r, j = self._get(offset=10_000)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(j["groups"], [])
        self.assertGreater(j["groups_total"], 0, "the total must still be reported")

    def test_the_reply_echoes_where_it_is(self):
        _, j = self._get(offset=3, match="exact")
        self.assertEqual(j["offset"], 3)
        self.assertEqual(j["match"], "exact")

    def test_an_absent_filter_reports_itself_as_all(self):
        """Rather than an empty string, which reads as 'no groups matched'."""
        _, j = self._get()
        self.assertEqual(j["match"], "all")

    def test_limit_is_clamped_rather_than_refused(self):
        """`output_budget`'s choice: a caller asking for more than the ceiling wants as
        much as it can get, not an error."""
        r, j = self._get(limit=10_000)
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(j["groups"]), serve._MCP_MAX_DUPLICATE_GROUPS)

    def test_the_default_page_is_the_finding_cap(self):
        _, j = self._get()
        self.assertEqual(len(j["groups"]), serve._MCP_MAX_FINDINGS)


class BadArgumentTest(_Base):
    """An unknown filter must fail CLOSED."""

    def test_an_unknown_match_is_refused_not_ignored(self):
        """Falling through to 'everything' would hand 15 exact groups to a caller that
        asked for plurals — which reads as 'there are no plural pairs', a confident wrong
        answer about the one thing being looked for."""
        r, j = self._get(match="plurals")
        self.assertEqual(r.status_code, 400, j)
        self.assertEqual(j["code"], "BAD_MATCH")

    def test_the_refusal_names_the_values_that_work(self):
        """Principle 4: name the call, not the constraint."""
        _, j = self._get(match="plurals")
        for kind in agent.DUPLICATE_MATCH_KINDS:
            self.assertIn(kind, j["error"])

    def test_following_the_refusal_succeeds(self):
        """Where a refusal names a call, a test should follow its instructions and assert
        they work — the only version of the assertion that proves anything."""
        _, bad = self._get(match="plurals")
        named = [k for k in agent.DUPLICATE_MATCH_KINDS if k in bad["error"]]
        for kind in named:
            with self.subTest(kind=kind):
                r, j = self._get(match=kind)
                self.assertEqual(r.status_code, 200, j)

    def test_a_non_numeric_offset_is_refused(self):
        r, j = self._get(offset="plural")
        self.assertEqual(r.status_code, 400, j)
        self.assertEqual(j["code"], "BAD_OFFSET")

    def test_a_negative_offset_is_floored_not_refused(self):
        """It names no ambiguity — 'before the start' is the start."""
        r, j = self._get(offset=-5)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(j["offset"], 0)

    def test_a_non_numeric_limit_is_refused(self):
        r, j = self._get(limit="lots")
        self.assertEqual(r.status_code, 400, j)
        self.assertEqual(j["code"], "BAD_LIMIT")

    def test_the_match_vocabulary_is_not_a_second_list(self):
        """A rule added to `duplicate_page_groups` must become a value the route ACCEPTS;
        a respelled set here is how it would become one the route rejects."""
        self.assertEqual(serve._DUPLICATE_MATCHES,
                         frozenset(agent.DUPLICATE_MATCH_KINDS))

    def test_every_kind_the_scan_emits_is_an_accepted_filter(self):
        """The property underneath that: whatever the scan can label, a caller can ask
        for. Holds even if the two lists are wired differently later."""
        for g in agent.duplicate_page_groups():
            with self.subTest(match=g["match"]):
                self.assertIn(g["match"], serve._DUPLICATE_MATCHES)


class ClientCopyTest(unittest.TestCase):
    """`mcp_server.py` may not import anything server-side, so its copies are declared and
    pinned rather than shared."""

    def test_the_match_kinds_agree_with_the_servers(self):
        self.assertEqual(tuple(mcp_server.DUPLICATE_MATCH_KINDS),
                         tuple(agent.DUPLICATE_MATCH_KINDS))

    def test_the_paging_bounds_agree_with_the_servers(self):
        """These appear in a tool DESCRIPTION, which is the only documentation a connector
        gets before its first call — a stale number is a lie told to every client."""
        self.assertEqual(mcp_server.MAX_FINDINGS, serve._MCP_MAX_FINDINGS)
        self.assertEqual(mcp_server.MAX_DUPLICATE_GROUPS,
                         serve._MCP_MAX_DUPLICATE_GROUPS)

    def test_the_schema_offers_the_three_parameters(self):
        tool = [t for t in mcp_server.CURATE_TOOLS
                if t["name"] == "find_duplicate_pages"][0]
        props = tool["inputSchema"]["properties"]
        self.assertEqual(set(props), {"match", "offset", "limit"})
        self.assertEqual(props["match"]["enum"], list(agent.DUPLICATE_MATCH_KINDS))

    def test_the_description_says_plural_groups_are_past_the_first_page(self):
        """The string IS the deliverable here: it is all a client knows before its first
        call, and not knowing this is precisely what stalled the cleanup."""
        d = [t for t in mcp_server.CURATE_TOOLS
             if t["name"] == "find_duplicate_pages"][0]["description"]
        self.assertIn("plural", d)
        self.assertIn("offset", d)


class DispatchLineTest(unittest.TestCase):
    """What `call_tool` says about a partial answer. The old line said only
    '(showing 15)' — true, and naming no way to see the rest."""

    class _C:
        def __init__(self, reply):
            self.reply = reply
            self.sent = {}

        def get(self, route, **params):
            self.sent = params
            return self.reply

    def _call(self, reply, **args):
        c = self._C(reply)
        return mcp_server.call_tool(c, "find_duplicate_pages", args), c

    def _reply(self, n_shown, total, **extra):
        r = {"ok": True, "groups_total": total, "groups_scanned": total, "offset": 0,
             "match": "all", "pages_total": total * 2,
             "groups": [{"key": f"k{i}", "match": "exact", "pages": []}
                        for i in range(n_shown)]}
        r.update(extra)
        return r

    def test_the_three_arguments_are_forwarded(self):
        """Declaring them in the schema and dropping them in dispatch is the gap that
        would leave the tool looking fixed."""
        _, c = self._call(self._reply(1, 1), match="plural", offset=15, limit=30)
        self.assertEqual(c.sent.get("match"), "plural")
        self.assertEqual(c.sent.get("offset"), 15)
        self.assertEqual(c.sent.get("limit"), 30)

    def test_a_partial_answer_names_the_next_offset(self):
        out, _ = self._call(self._reply(15, 145))
        self.assertIn("1-15", out)
        self.assertIn("offset=15", out)

    def test_a_partial_unfiltered_answer_points_at_the_plural_filter(self):
        out, _ = self._call(self._reply(15, 145))
        self.assertIn("plural", out)

    def test_a_complete_answer_names_no_next_page(self):
        """Or every reader is sent looking for groups that are not there."""
        out, _ = self._call(self._reply(3, 3))
        self.assertNotIn("offset=", out)

    def test_an_empty_page_past_the_end_does_not_read_as_none_found(self):
        """A pager's termination and a genuinely empty report are different facts, and
        the old single sentence said the same thing for both."""
        out, _ = self._call(self._reply(0, 145, offset=145, match="plural"))
        self.assertIn("end of the list", out)
        self.assertNotIn("No duplicate-looking page titles found", out)

    def test_a_genuinely_empty_filtered_report_says_which_filter(self):
        out, _ = self._call(self._reply(0, 0, match="plural"))
        self.assertIn("plural", out)

    def test_a_genuinely_empty_report_is_unchanged(self):
        out, _ = self._call(self._reply(0, 0))
        self.assertIn("No duplicate-looking page titles found", out)


if __name__ == "__main__":
    unittest.main()
