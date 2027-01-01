"""A title-map rebuild keeps the compiled patterns and prunes the dead ones.

`_title_regex_cache` and `_title_tokens_cache` are pure functions of the title STRING —
the pattern is `_title_alts(title)` plus module constants, the tokens are the title's
folded \\w+ words — so nothing a rebuild changes can make an entry for a surviving title
wrong. They used to be cleared on every rebuild, which made a single stale-cache rebuild
re-pay cold compilation of the whole corpus. Measured on a 6,000-title single-vocabulary
fixture, autolinking a fully-warm page straight after a rebuild:

    patterns KEPT       0.23s
    patterns CLEARED   18.60s      80x

The live wiki is 22,174 titles and compilation is superlinear in a name's word count, so
that is a floor rather than the figure. The backstop fires whenever a page is written by
something outside this process — `relink.py`, a hand edit — so this is paid routinely.

What must STILL be cleared is `_no_autolink_titles`, which is read from each page's
frontmatter: it is wiki state, not a function of the title, so a page gaining or losing
`no_autolink: true` has to be picked up. CLAUDE.md's standing warning that this
invalidation logic "has been a repeat bug source" is why that is pinned here directly.

Retention's PRESENCE cannot be mutation-tested, for `test_autolink_lazy_compile`'s reason:
clearing the caches makes the autolinker slower and not wrong. The PRUNE can be, and is.
Counts, never timings — `test_inbox_listing`'s rule.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent
from harness import TempWiki


class TitleCacheRetentionTest(unittest.TestCase):

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.ent = agent.WIKI_DIR / "entities"
        self.ent.mkdir(parents=True, exist_ok=True)

    def _page(self, slug, title, body="Body text.", extra=""):
        (self.ent / f"{slug}.md").write_text(
            f'---\ntitle: "{title}"\ntype: entity\n{extra}---\n\n'
            f'# {title}\n\n## Overview\n\n{body}\n', encoding="utf-8")

    def _rebuild(self):
        """Exactly what the mtime backstop does when it finds an unvetted write."""
        agent._title_map_cache = None
        agent._build_title_map()

    def _warm(self, *titles):
        for t in titles:
            agent._build_title_regex(t)
        return len(agent._title_regex_cache)

    def test_a_rebuild_keeps_the_pattern_of_a_title_that_still_exists(self):
        self._page("acme", "Acme Corporation")
        self._rebuild()
        self._warm("Acme Corporation")
        self.assertIn("Acme Corporation", agent._title_regex_cache)
        self._rebuild()
        self.assertIn("Acme Corporation", agent._title_regex_cache,
                      "the rebuild discarded a pattern for a title that still exists — "
                      "every rebuild then re-pays cold compilation of the whole corpus")

    def test_a_rebuild_prunes_the_pattern_of_a_title_that_is_gone(self):
        self._page("acme", "Acme Corporation")
        self._page("beta", "Beta Industries")
        self._rebuild()
        self._warm("Acme Corporation", "Beta Industries")
        (self.ent / "beta.md").unlink()
        self._rebuild()
        self.assertIn("Acme Corporation", agent._title_regex_cache)
        self.assertNotIn("Beta Industries", agent._title_regex_cache,
                         "a pattern for a deleted page's title was kept — these would "
                         "grow without bound across a long-running process")

    def test_the_token_cache_is_pruned_the_same_way(self):
        self._page("acme", "Acme Corporation")
        self._page("beta", "Beta Industries")
        self._rebuild()
        agent._title_tokens_cache["Acme Corporation"] = frozenset({"acme", "corporation"})
        agent._title_tokens_cache["Beta Industries"] = frozenset({"beta", "industries"})
        (self.ent / "beta.md").unlink()
        self._rebuild()
        self.assertIn("Acme Corporation", agent._title_tokens_cache)
        self.assertNotIn("Beta Industries", agent._title_tokens_cache)

    def test_a_renamed_title_does_not_keep_its_old_pattern(self):
        """The hazard the old clear was reaching for, stated as a behaviour."""
        self._page("acme", "Acme Corporation")
        self._rebuild()
        self._warm("Acme Corporation")
        self._page("acme", "Acme Holdings")        # retitled in place
        self._rebuild()
        self.assertNotIn("Acme Corporation", agent._title_regex_cache)
        self.assertEqual([t for t, _ in agent._title_map_cache], ["Acme Holdings"])

    def test_no_autolink_is_still_rebuilt_from_frontmatter(self):
        """This one is wiki STATE and must not be retained. Both directions."""
        self._page("acme", "Acme Corporation", extra="no_autolink: true\n")
        self._rebuild()
        self.assertIn("acme corporation", agent._no_autolink_titles)
        self._page("acme", "Acme Corporation")     # flag removed
        self._rebuild()
        self.assertNotIn("acme corporation", agent._no_autolink_titles,
                         "a page that lost no_autolink: true is still excluded from "
                         "linking — the set was retained instead of rebuilt")

    def test_an_alias_is_pruned_with_its_page(self):
        self._page("acme", "Acme Corporation", extra='aliases: ["Acme"]\n')
        self._rebuild()
        self._warm("Acme")
        (self.ent / "acme.md").unlink()
        self._rebuild()
        self.assertNotIn("Acme", agent._title_regex_cache)

    def test_output_is_identical_whether_patterns_were_kept_or_cleared(self):
        """The oracle: retention is a cost change, never a behaviour change."""
        self._page("acme", "Acme Corporation")
        self._page("beta", "Beta Industries")
        self._page("subject", "Subject",
                   body="Acme Corporation met Beta Industries about Acme Corporation.")
        target = self.ent / "subject.md"
        original = target.read_text(encoding="utf-8")

        self._rebuild()
        agent._autolink({"path": "wiki/entities/subject.md"})
        with_cleared = target.read_text(encoding="utf-8")

        target.write_text(original, encoding="utf-8")
        self._rebuild()
        agent._autolink({"path": "wiki/entities/subject.md"})   # patterns now warm
        target.write_text(original, encoding="utf-8")
        self._rebuild()                                          # keeps them
        self.assertTrue(agent._title_regex_cache, "fixture warmed nothing")
        agent._autolink({"path": "wiki/entities/subject.md"})
        with_kept = target.read_text(encoding="utf-8")

        self.assertEqual(with_cleared, with_kept,
                         "a kept pattern produced different output from a fresh one")

    def test_a_rebuild_does_not_recompile_what_it_kept(self):
        """Counted, not timed: _title_alts is the expensive half of a compile."""
        self._page("acme", "Acme Corporation Of North America")
        self._rebuild()
        self._warm("Acme Corporation Of North America")
        calls = [0]
        real = agent._title_alts

        def spy(t):
            calls[0] += 1
            return real(t)

        agent._title_alts = spy
        try:
            self._rebuild()
            agent._build_title_regex("Acme Corporation Of North America")
        finally:
            agent._title_alts = real
        self.assertEqual(calls[0], 0,
                         "the pattern was rebuilt after a rebuild that should have "
                         "kept it")


if __name__ == "__main__":
    unittest.main()
