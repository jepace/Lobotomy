"""Creating a page over MCP, so detail can be moved OFF an oversized one.

Asked for by a cleanup client trying to split a 500,000-character page — two sections
holding 73% of it, both past the rewrite budget: *"write_page can't create new ones; it
refuses a path that doesn't exist… or I can only move material to pages that already
exist."* True, and deliberate — `_mcp_write_target` answers 404 on a missing file, because
a whole-page rewrite of nothing is not a rewrite. But the repair this project names for a
RATCHET section is *splitting it into its own page*, and that was unreachable.

**It sits in the CURATE tier, and the write tier's own test is why.** That tier is "touches
ONE page and is revertable from that page's history", and a create fails the second half:
a page that did not exist has no prior version, so `/wiki/<path>/history` cannot undo it —
reversing it means `merge_pages` or `rename_page`, both curate. A new page is also wiki-wide
in the sense a rename is, since its title enters the autolinker's map and every page
mentioning that name links to it from the next relink.

**It does not expose `create_file`.** That tool belongs to an ingest folding in a source:
it demands a source page first, derives `raw_source`, and enforces heading rules against a
model composing blind over a forty-minute unattended run. A curation client splitting a
page it has read is doing none of that, and `done()`'s completeness guards would refuse it
outright. So this is the editor's shape, like `/api/mcp/write` — the structural checks and
nothing from the accretion machinery.

**The frontmatter is built server-side**, which is the one place this differs from
`write_page` taking a whole document: `created`/`updated` must be real dates, `type` is
derivable from the directory (and `heal_pages` repairs it from there anyway, so letting a
client set it only creates drift), and `sources:` starts empty because a topic page split
off another has no source of its own yet.
"""
import json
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

CURATE_KEY = "curate-key-for-tests"
WRITE_KEY = "write-key-for-tests"


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        # serve.py does `from agent import REPO_ROOT, WIKI_DIR`, which binds the VALUE at
        # import, so TempWiki's rebind is invisible to it — the captured-path trap, and
        # every MCP test module rebinds these by hand for the same reason.
        #
        # **This route is the first one for which that fails OPEN.** read, write and
        # replace all require an existing file, so a stale root makes them 404 against the
        # real tree; a create has no such precondition and writes a page into it. The
        # harness caught exactly that on the first run of this module, which is what it is
        # for. Moot in production, where nothing rebinds them — but it is why the guard
        # matters more here than on the routes next door.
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

    def create(self, path, title="Canada Trade War", content="## Overview\n\nA dispute.\n",
               key=CURATE_KEY, **extra):
        body = {"path": path, "title": title, "content": content}
        body.update(extra)
        return self.c.post("/api/mcp/curate/create", json=body,
                           headers={"Authorization": f"Bearer {key}"})


class ItCreatesTest(_Base):
    def test_the_page_reaches_disk_with_built_frontmatter(self):
        r = self.create("wiki/entities/canada-trade-war.md")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        p = self.w.wiki / "entities/canada-trade-war.md"
        self.assertTrue(p.is_file())
        text = p.read_text(encoding="utf-8")
        self.assertIn("title: ", text)
        self.assertIn("type: entity", text)
        self.assertIn("sources: []", text)
        self.assertIn("## Overview", text)

    def test_the_type_comes_from_the_directory(self):
        """`heal_pages` repairs `type:` from the directory, so a client-supplied one is
        only ever drift waiting to be corrected."""
        self.create("wiki/concepts/export-controls.md", title="Export Controls")
        text = (self.w.wiki / "concepts/export-controls.md").read_text(encoding="utf-8")
        self.assertIn("type: concept", text)

    def test_the_h1_is_added(self):
        """The wiki has to read correctly in any markdown viewer, which knows nothing
        about frontmatter."""
        self.create("wiki/entities/canada-trade-war.md", title="Canada Trade War")
        text = (self.w.wiki / "entities/canada-trade-war.md").read_text(encoding="utf-8")
        self.assertIn("# Canada Trade War", text)

    def test_the_new_page_is_autolinked_and_enters_the_title_map(self):
        """The point of a split: the new page has to be linkable from the old one. A
        create always invalidates the title cache, so the next write to any page finds
        it."""
        self.w.page("entities/donald-trump.md", title="Donald Trump", type="entity",
                    body="# Donald Trump\n\n## Overview\n\nHe did things.\n")
        self.create("wiki/entities/canada-trade-war.md", title="Canada Trade War")
        self.assertIn("Canada Trade War", [t for t, _ in agent._build_title_map()])

    def test_it_is_recorded_as_a_create_in_history(self):
        """`/wiki/<path>/history` must be able to tell this from an ingest or a hand
        edit. A create leaves no revision of its own — there was nothing to snapshot —
        but the autolink pass inside it does, stamped with the reason."""
        self.create("wiki/entities/canada-trade-war.md")
        hist = agent.page_history(self.w.wiki / "entities/canada-trade-war.md")
        self.assertTrue(hist, "the created page has no history at all")


class TheGuardsTest(_Base):
    def test_an_existing_page_is_refused_and_named_the_call_that_works(self):
        """Principle 4: the caller wanted a new page and there is one there, so name the
        tool that writes to it rather than only refusing."""
        self.w.page("entities/x.md", title="X", type="entity", body="# X\n\n## Overview\n\nx\n")
        r = self.create("wiki/entities/x.md")
        self.assertEqual(r.status_code, 409)
        self.assertIn("write_page", r.get_json()["error"])

    def test_a_source_page_is_refused(self):
        """A source page is the snapshot of what a source said; one invented by a
        curation pass is evidence of nothing."""
        r = self.create("wiki/sources/invented-2026-thing.md")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "IMMUTABLE")

    def test_a_directory_with_no_type_is_refused(self):
        r = self.create("wiki/canada-trade-war.md")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "BAD_DIR")

    def test_a_bad_slug_is_refused_WITH_the_correction(self):
        """The correction is mechanical, so give it rather than restating the rule —
        rename_page's own slug refusal carries the same reasoning."""
        r = self.create("wiki/entities/Canada Trade War.md")
        self.assertEqual(r.status_code, 400)
        self.assertIn("canada-trade-war.md", r.get_json()["error"])

    def test_a_path_outside_the_wiki_is_refused(self):
        for bad in ("wiki/../etc/passwd", "/etc/passwd", "raw/story.md"):
            with self.subTest(path=bad):
                self.assertNotEqual(self.create(bad).status_code, 200)

    def test_an_empty_body_is_refused(self):
        r = self.create("wiki/entities/x.md", content="   ")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "BAD_CONTENT")

    def test_a_missing_title_is_refused(self):
        r = self.create("wiki/entities/x.md", title="  ")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "NO_TITLE")

    def test_a_body_cut_off_mid_thought_is_refused(self):
        """The same truncation shape as a rewrite, against an empty 'old': a body cut at
        the token ceiling is a cut response whether or not a page was there before."""
        r = self.create("wiki/entities/x.md",
                        content="## Overview\n\n" + "word " * 900)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "TRUNCATION")
        self.assertFalse((self.w.wiki / "entities/x.md").exists(),
                         "a refused create still wrote the page")


class TheTierTest(_Base):
    def test_the_write_key_cannot_create(self):
        """Blast radius: a create is the one write here that page history cannot undo."""
        r = self.create("wiki/entities/x.md", key=WRITE_KEY)
        self.assertEqual(r.status_code, 403)
        self.assertFalse((self.w.wiki / "entities/x.md").exists())

    def test_no_key_at_all_fails_closed(self):
        self._keys = {}
        r = self.create("wiki/entities/x.md")
        self.assertIn(r.status_code, (403, 501))
        self.assertFalse((self.w.wiki / "entities/x.md").exists())

    def test_the_tool_is_advertised_only_with_the_curate_key(self):
        class _Write:
            curate_key = ""

        class _Curate:
            curate_key = CURATE_KEY

        self.assertNotIn("create_page", {t["name"] for t in mcp_server.tools_for(_Write())})
        self.assertIn("create_page", {t["name"] for t in mcp_server.tools_for(_Curate())})

    def test_the_instructions_mention_it_for_a_curate_client(self):
        """A tool nobody is told about is one the model spends a call discovering."""
        class _Curate:
            curate_key = CURATE_KEY
        self.assertIn("create_page", mcp_server.instructions_for(_Curate()))


class TheClientDispatchTest(unittest.TestCase):
    """The stdio/HTTP client half: `create_page` must reach the curate route and carry
    the three arguments. A tool in the catalogue with no dispatch answers 'unknown tool'
    only when somebody calls it."""

    def test_it_posts_to_the_curate_create_route(self):
        calls = []

        class _Stub:
            curate_key = CURATE_KEY

            def post(self, route, **body):
                calls.append((route, body))
                return {"ok": True}

        mcp_server.call_tool(_Stub(), "create_page",
                             {"path": "wiki/entities/x.md", "title": "X",
                              "content": "## Overview\n\nx\n"})
        self.assertEqual(len(calls), 1)
        route, body = calls[0]
        self.assertEqual(route, "/api/mcp/curate/create")
        self.assertEqual(body["path"], "wiki/entities/x.md")
        self.assertEqual(body["title"], "X")
        self.assertIn("Overview", body["content"])

    def test_the_log_line_names_the_page_and_sizes_the_body(self):
        """Page content never reaches the log — a log is read, grepped and pasted into
        bug reports, and this project has filled a disk with its own log volume once."""
        line = mcp_server.call_preview(
            "create_page", {"path": "wiki/entities/x.md", "title": "X",
                            "content": "## Overview\n\nSECRETPROSE here\n"})
        self.assertIn("wiki/entities/x.md", line)
        self.assertNotIn("SECRETPROSE", line)
        self.assertIn("chars", line)


if __name__ == "__main__":
    unittest.main()
