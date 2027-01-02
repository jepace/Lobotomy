"""What does this wiki already know about the things in a piece of someone else's prose?

`POST /api/lookup` and `agent.lookup_text`, asked for as the interesting half of a Gmail
sidebar: *"would it make sense to do something like that for lobotomy... what features
would be cool and useful?"* Saving an email to the reading list needed no new server code
at all — `/api/push` already takes `content`, `title`, `author` and `source`. This is the
half nothing here could answer: take prose nobody wrote for the wiki and report which
pages it is ALREADY about.

Three properties this module is really about, and only the third is about matching:

- **It exposes no page body** (`NoBodyLeakTest`). That is the whole reason a narrow
  credential for it is worth having rather than reusing `mcp_key`: the answer is *which*
  pages are relevant plus the one descriptive line the index already shows, so the key can
  sit in somebody else's cloud — an Apps Script property — without handing that script
  read access to 22,000 pages.
- **The key hierarchy runs one way** (`AuthTest`). `mcp_key` and `curate_key` satisfy it
  because they can already read every page, so refusing them would be a route answering
  501 to a credential strictly more powerful than the one it wants. `push_key` does NOT,
  and must not: it rides on a phone and in a browser bookmark and the whole point of
  separate secrets is that widening one is a decision, not a convenience.
- **The matching is the autolinker's, not a second implementation** (`MatchingTest`,
  `NotAMentionTest`). This file's most-repeated bug is two readers of one thing drifting —
  three readers of a lookup list, two readers of what a heading IS — and "does this name
  appear in this prose" is exactly what `_build_title_regex` answers. Reusing it is what
  makes aliases, `_esc_flex`, the diacritic fold and group 1 all come free, and group 1 is
  the one that matters most here: a mail body is mostly tracking URLs, and a hand-written
  matcher would have reported the page "Meta" because a link contained `/meta/`.

`SingleWordTest` is the one genuinely new rule, and it is `bleeding_titles.py`'s finding
rather than an invention: the wiki reports on itself, because a proper noun is written
capitalised and a common noun is not. Its stated limit is pinned too — a capital by
POSITION still matches, because narrowing to mid-sentence capitals would drop a
newsletter's headlines, which is the commonest thing anybody will paste in here.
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

LOOKUP_KEY = "lookup-key-for-tests"
WRITE_KEY = "write-key-for-tests"
CURATE_KEY = "curate-key-for-tests"
PUSH_KEY = "push-key-for-tests"

SECRET = "The classified detail nobody outside the wiki should read."


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self._saved = (serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT)
        serve.WIKI_DIR = self.w.wiki
        serve.REPO_ROOT = agent.REPO_ROOT = self.w.root
        self.addCleanup(self._restore)
        agent._title_map_cache = None
        self.addCleanup(setattr, agent, "_title_map_cache", None)

    def _restore(self):
        serve.WIKI_DIR, serve.REPO_ROOT, agent.REPO_ROOT = self._saved

    def page(self, rel, title, body=None, **kw):
        kw.setdefault("type", "entity")
        if body is None:
            body = f"## Overview\n\n{title} is a thing that exists.\n\n{SECRET}\n"
        self.w.page(rel, title=title, body=body, **kw)
        agent._title_map_cache = None
        return self.w.wiki / rel

    def look(self, text, **kw):
        return agent.lookup_text(text, **kw)

    def paths(self, text, **kw):
        return [m["path"] for m in self.look(text, **kw)["matches"]]


class MatchingTest(_Base):
    def test_a_plain_mention_matches(self):
        self.page("entities/donald-trump.md", "Donald Trump")
        self.assertEqual(self.paths("Did you see what Donald Trump said?"),
                         ["entities/donald-trump.md"])

    def test_an_alias_matches(self):
        """Aliases are in the autolinker's map, so reusing the map is what gets them."""
        self.page("entities/pge.md", "Pacific Gas and Electric Company",
                  aliases=["PG&E"])
        self.assertEqual(self.paths("the PG&E bill went up again"), ["entities/pge.md"])

    def test_a_page_named_twice_is_ONE_result_under_its_longest_name(self):
        """Deduped by target page, because a reader does not care which of a page's names
        the text happened to use — the once-per-section budget's own reasoning."""
        self.page("entities/donald-trump.md", "Donald Trump", aliases=["Trump"])
        out = self.look("Donald Trump said it, and Trump repeated it.")
        self.assertEqual(len(out["matches"]), 1, out["matches"])
        m = out["matches"][0]
        self.assertEqual(m["matched"], "Donald Trump")
        self.assertEqual(m["count"], 2)
        self.assertCountEqual(m["names"], ["Donald Trump", "Trump"])

    def test_an_accented_title_matches_prose_that_drops_the_accent(self):
        self.page("entities/peter-magyar.md", "Péter Magyar")
        self.assertEqual(self.paths("Peter Magyar is in the news"),
                         ["entities/peter-magyar.md"])

    def test_a_curly_apostrophe_matches_a_straight_one(self):
        self.page("concepts/noahs-ark-scans.md", "Noah's Ark Scans", type="concept")
        self.assertEqual(self.paths("about the Noah\u2019s Ark Scans project"),
                         ["concepts/noahs-ark-scans.md"])

    def test_a_name_spanning_a_LINE_BREAK_matches(self):
        """`_title_alts` joins a title's words with `\\s+`, so a name may wrap — and an
        email is hard-wrapped, which is the text this runs on. The phrase gate compares a
        whitespace-collapsed form for exactly this reason; without the collapse the match
        is lost silently."""
        self.page("entities/donald-trump.md", "Donald Trump")
        self.assertEqual(self.paths("a message about Donald\nTrump and the rest"),
                         ["entities/donald-trump.md"])

    def test_a_comma_in_the_title_is_optional_in_the_text(self):
        """The campus case: the page is "University of California, Merced" and prose drops
        the comma. The gate has to drop it from both sides or the real pattern, which
        allows it, is never reached."""
        self.page("entities/uc-merced.md", "University of California, Merced")
        self.assertEqual(self.paths("she teaches at University of California Merced now"),
                         ["entities/uc-merced.md"])

    def test_the_most_mentioned_page_comes_first(self):
        self.page("entities/acme.md", "Acme Corporation")
        self.page("entities/globex.md", "Globex Industries")
        out = self.paths("Globex Industries and Acme Corporation met. "
                         "Acme Corporation then sued Acme Corporation.")
        self.assertEqual(out, ["entities/acme.md", "entities/globex.md"])

    def test_the_blurb_is_the_line_the_index_shows(self):
        """`first_desc_line` was hoisted out of `_rebuild_index` precisely so the index,
        a hovercard and this cannot describe one page three ways."""
        p = self.page("entities/acme.md", "Acme Corporation")
        m = self.look("about Acme Corporation")["matches"][0]
        self.assertEqual(m["blurb"],
                         agent.first_desc_line(p.read_text(encoding="utf-8")))

    def test_the_type_and_url_come_back(self):
        self.page("concepts/tariffs.md", "Tariffs", type="concept")
        m = self.look("Tariffs are back")["matches"][0]
        self.assertEqual(m["type"], "concept")
        self.assertEqual(m["url"], "/wiki/concepts/tariffs.md")


class NotAMentionTest(_Base):
    """Group 1 of the production regex, which is why reusing it was the design."""

    def test_a_title_inside_a_URL_is_not_a_mention(self):
        """The Gmail case exactly: a mail body is mostly tracking links, and a page called
        Meta must not be reported because a link path contained /meta/."""
        self.page("concepts/meta.md", "Meta", type="concept")
        self.assertEqual(
            self.paths("Read it at https://example.com/Meta/story?utm_source=nl"), [])

    def test_a_title_inside_a_code_span_is_not_a_mention(self):
        self.page("concepts/container.md", "Container", type="concept")
        self.assertEqual(self.paths("run `Container.exe` first"), [])

    def test_a_partial_word_is_not_a_mention(self):
        self.page("entities/acme.md", "Acme Corporation")
        self.assertEqual(self.paths("the Acme Corporations Ltd filing"), [])

    def test_a_no_autolink_page_is_skipped(self):
        """That flag means the title is also a common word and bleeds onto prose — which
        is this feature's own problem in its purest form, so the flag that declares it is
        honoured. It stays in the title map for `lookup_titles`, which needs it."""
        self.page("concepts/notes.md", "Notes", type="concept", no_autolink=True)
        self.assertEqual(self.paths("Notes from the meeting are attached"), [])
        self.assertIn("notes", agent._no_autolink_titles)

    def test_a_deprecated_page_is_skipped(self):
        p = self.page("entities/acme.md", "Acme Corporation")
        p.write_text(p.read_text(encoding="utf-8")
                     .replace("type: entity", "type: entity\ndeprecated: true"),
                     encoding="utf-8")
        agent._title_map_cache = None
        self.assertEqual(self.paths("about Acme Corporation"), [])


class SingleWordTest(_Base):
    def test_a_one_word_title_in_LOWERCASE_is_not_a_mention(self):
        self.page("concepts/power.md", "Power", type="concept")
        self.assertEqual(self.paths("we need more power at the office"), [])

    def test_a_one_word_title_CAPITALISED_is_a_mention(self):
        self.page("concepts/power.md", "Power", type="concept")
        self.assertEqual(self.paths("the Power page needs work"),
                         ["concepts/power.md"])

    def test_a_MULTI_word_title_needs_no_capital(self):
        """A hurried email writing "donald trump" is unambiguous, and requiring a capital
        there would lose real matches."""
        self.page("entities/donald-trump.md", "Donald Trump")
        self.assertEqual(self.paths("donald trump said so"),
                         ["entities/donald-trump.md"])

    def test_the_stated_limit_a_capital_by_POSITION_still_matches(self):
        """Pinned as the declared trade, not as a win: narrowing to mid-sentence capitals
        — which is what bleeding_titles.py does over a whole wiki — would drop a
        newsletter's headlines, the commonest thing anybody will paste in here."""
        self.page("concepts/power.md", "Power", type="concept")
        self.assertEqual(self.paths("Power outages again this winter."),
                         ["concepts/power.md"])


class NoBodyLeakTest(_Base):
    """The property the narrow credential exists for."""

    def test_no_page_body_is_returned(self):
        self.page("entities/acme.md", "Acme Corporation")
        out = self.look("about Acme Corporation")
        self.assertTrue(out["matches"])
        self.assertNotIn(SECRET, repr(out))

    def test_the_result_carries_only_the_declared_fields(self):
        """A field added later without thinking is how a body starts leaking one key at a
        time, so the shape is pinned rather than merely sampled."""
        self.page("entities/acme.md", "Acme Corporation")
        m = self.look("about Acme Corporation")["matches"][0]
        self.assertEqual(set(m), {"path", "matched", "count", "names",
                                  "title", "blurb", "type", "url"})


class BoundsTest(_Base):
    def test_a_long_text_is_truncated_and_says_so(self):
        self.page("entities/acme.md", "Acme Corporation")
        text = ("x " * agent._LOOKUP_TEXT_LIMIT) + " Acme Corporation"
        out = self.look(text)
        self.assertTrue(out["text_truncated"])
        self.assertEqual(out["matches"], [],
                         "the tail past the cap was scanned anyway")

    def test_the_limit_bounds_the_list_and_the_total_still_reports(self):
        """A capped list that looked complete is how a report lies; `matches_total` is
        what `find_duplicate_pages` learned to carry."""
        for i in range(5):
            self.page(f"entities/acme-{i}.md", f"Acme Number {i}")
        out = self.look(" ".join(f"Acme Number {i}" for i in range(5)), limit=2)
        self.assertEqual(len(out["matches"]), 2)
        self.assertEqual(out["matches_total"], 5)

    def test_empty_text_is_not_an_error(self):
        self.page("entities/acme.md", "Acme Corporation")
        for t in ("", "   ", None):
            with self.subTest(t=t):
                self.assertEqual(self.look(t)["matches"], [])


class RouteTest(_Base):
    def setUp(self):
        super().setUp()
        serve.app.config["TESTING"] = True
        self.c = serve.app.test_client()
        self._keys = {"lookup_key": LOOKUP_KEY, "mcp_key": WRITE_KEY,
                      "curate_key": CURATE_KEY, "push_key": PUSH_KEY}
        _p = mock.patch.object(serve, "_api_key", lambda n: self._keys.get(n, ""))
        _p.start()
        self.addCleanup(_p.stop)
        self.page("entities/acme.md", "Acme Corporation")

    def post(self, key=LOOKUP_KEY, **body):
        h = {"Authorization": f"Bearer {key}"} if key else {}
        return self.c.post("/api/lookup", json=body, headers=h)

    def test_it_answers_with_the_matches(self):
        r = self.post(text="a note about Acme Corporation")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual([m["path"] for m in r.get_json()["matches"]],
                         ["entities/acme.md"])

    def test_text_is_required(self):
        self.assertEqual(self.post().status_code, 400)
        self.assertEqual(self.post(text="   ").status_code, 400)
        self.assertEqual(self.post(text=42).status_code, 400)

    def test_a_bad_limit_is_refused_and_a_big_one_is_clamped(self):
        self.assertEqual(self.post(text="Acme Corporation", limit="lots").status_code, 400)
        r = self.post(text="Acme Corporation", limit=10_000)
        self.assertEqual(r.status_code, 200)

    def test_GET_is_not_offered(self):
        """A mail body belongs in a request body, not in a query string that lands in the
        access log, in Referer headers and in this server's own slow-request line."""
        self.assertEqual(self.c.get("/api/lookup").status_code, 405)

    def test_the_route_leaks_no_body_either(self):
        r = self.post(text="a note about Acme Corporation")
        self.assertNotIn(SECRET, r.get_data(as_text=True))


class AuthTest(RouteTest):
    def test_no_bearer_is_refused(self):
        self.assertEqual(self.post(key=None, text="Acme Corporation").status_code, 401)

    def test_a_wrong_key_is_refused(self):
        self.assertEqual(self.post(key="nope", text="Acme Corporation").status_code, 403)

    def test_the_two_keys_that_can_already_read_everything_also_work(self):
        """Refusing them would be a route answering 501-shaped refusals to a credential
        strictly more powerful than the one it wants."""
        for k in (WRITE_KEY, CURATE_KEY):
            with self.subTest(key=k):
                self.assertEqual(self.post(key=k, text="Acme Corporation").status_code,
                                 200)

    def test_the_PUSH_key_does_NOT_work(self):
        """It rides on a phone and in a browser bookmark and can only add a reading-list
        item. Widening it is a decision, not a convenience."""
        self.assertEqual(self.post(key=PUSH_KEY, text="Acme Corporation").status_code,
                         403)
        self.assertNotIn("push_key", serve._KEY_SUPERSETS.get("lookup_key", ()))

    def test_it_fails_closed_with_no_key_configured(self):
        """`"" == ""` authenticating everyone is the failure `_api_auth` exists to avoid."""
        self._keys = {}
        r = self.post(key="anything", text="Acme Corporation")
        self.assertEqual(r.status_code, 501)


class SettingsKeyTest(_Base):
    def test_the_lookup_key_can_be_minted_from_settings(self):
        """Hand-editing config.json on the jail is what the settings page exists to avoid,
        so a key that cannot be generated there is a key nobody rotates."""
        self.assertIn("lookup_key", serve._SETTINGS_KEYS)

    def test_every_settings_key_has_its_own_UI_entry(self):
        """The template's JS used a two-way boolean, so every name that was not
        'curate_key' resolved to the MCP key's own element ids — generating a lookup key
        would have overwritten the connector header with it and said nothing. The table is
        the fix; this asserts it covers what the server will mint."""
        tpl = (TOOLS / "templates" / "settings.html").read_text(encoding="utf-8")
        import re
        block = re.search(r"const KEY_UI = \{(.*?)\n\};", tpl, re.S)
        self.assertIsNotNone(block, "KEY_UI table not found in settings.html")
        for k in serve._SETTINGS_KEYS:
            with self.subTest(key=k):
                self.assertIn(k + ":", block.group(1))
        # The string this forbids appears in the comment ABOVE the table, explaining the
        # bug — this file's oldest trap, committed inside the test written to catch it. So
        # the comments come off first and the assertion reads the code.
        import re as _re
        code = _re.sub(r"(?m)^\s*//.*$", "", tpl)
        self.assertNotIn("which === 'curate_key'", code,
                         "the two-way boolean is back")


if __name__ == "__main__":
    unittest.main()
