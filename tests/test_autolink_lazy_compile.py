"""`_autolink` compiles a title's pattern on the first line it could appear on.

`_title_alts` emits an alternative for every contiguous word sub-span of a title, so the
pattern grows superlinearly with the name — measured at 0.9ms for one word, 38.9ms at
five and 105.8ms at seven. Compiling one per candidate title is the dominant cost of a
cold autolink.

CLAUDE.md records lazy compilation being measured and REJECTED, and that measurement was
correct about the page it was taken on: on a 141KB page 100% of the titles surviving the
body prefilter reach a line, so deferring saves nothing. The per-line gate's selectivity
is a function of how many lines there are. On a 1.7KB page only 18.3% of survivors reach
one. A curation pass works almost entirely on small pages — emptying a one-word page
writes ~200 characters — so the case the rejection did not cover was the expensive one.

Measured end to end, 8,000 titles against a small page: 6,983 survivors, 1,488 patterns
actually compiled, 12.58s against ~140.5s.

**This cannot be mutation-tested in the CAUGHT sense for its PRESENCE** — deleting the
laziness makes the autolinker slower and not wrong, and no test can catch that as a
failure. What is testable, and what this module asserts, is its CORRECTNESS: that a
lazily-compiled pass produces byte-identical output to an eagerly-compiled one, and that
the compiles really are skipped (counted, never timed — `test_inbox_listing`'s rule).
"""
import random
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent
from harness import TempWiki

# One vocabulary for titles and prose, or the body prefilter rejects everything and every
# assertion below passes trivially over an empty candidate set. That is the trap three
# benchmarks in CLAUDE.md fell into, and the fixture check below is what pins it.
VOCAB = (
    "Russia Ukraine Moscow Brussels Portugal Ceasefire Elections Sanctions Energy Offer "
    "Talks Government Parliament Ministry Council Agreement Summit Security Defense "
    "Policy Treaty Border Federal National State European Eastern Special Strategic "
    "Joint Former Acting Deputy Regional Central Committee Department Office Commission "
    "Authority Bureau Agency Vladimir Putin Sergei Lavrov Antonio Costa Congress Senate "
    "Court Justice Reform Crisis Report Review Program Fund"
).split()


def _corpus(w, rnd, n=900):
    """n entity pages whose titles are drawn from the same words as the prose."""
    ent = agent.WIKI_DIR / "entities"
    ent.mkdir(parents=True, exist_ok=True)
    titles, seen = [], set()
    while len(titles) < n:
        k = rnd.choices([1, 2, 3, 4, 5], weights=[18, 34, 22, 17, 9])[0]
        t = " ".join(rnd.choice(VOCAB) for _ in range(k))
        if t in seen:
            continue
        seen.add(t)
        f = ent / f"{agent._slug_for(t)}.md"
        if f.exists():
            continue
        f.write_text(
            f'---\ntitle: "{t}"\ntype: entity\n---\n\n# {t}\n\n## Overview\n\nA page.\n',
            encoding="utf-8")
        titles.append(t)
    return titles


def _small_page(rnd, paras=10, words=14):
    """The shape putin.md was: a short page, a handful of lines."""
    out = ["---", 'title: "Subject Page"', "type: entity", "---", "",
           "# Subject Page", "", "## Overview", ""]
    for _ in range(paras):
        out.append(" ".join(rnd.choice(VOCAB) for _ in range(words)) + ".")
        out.append("")
    return "\n".join(out)


class LazyCompileTest(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        rnd = random.Random(99)
        self.titles = _corpus(self.w, rnd)
        self.p = agent.WIKI_DIR / "entities" / "subject-page.md"
        self.p.write_text(_small_page(rnd), encoding="utf-8")
        self.original = self.p.read_text(encoding="utf-8")
        agent._title_map_cache = None
        agent._title_regex_cache.clear()
        agent._title_tokens_cache.clear()
        self.title_map = agent._build_title_map()

    # ---------------------------------------------------------------- fixture

    def _survivors(self):
        body = self.p.read_text(encoding="utf-8")
        body_tokens = set(re.findall(r"\w+", agent._fold_diacritics(body).lower()))
        out = []
        for t, _ in self.title_map:
            need = frozenset(re.findall(r"\w+", agent._fold_diacritics(t).lower()))
            if need and need <= body_tokens:
                out.append(t)
        return out

    def test_the_fixture_defeats_the_body_prefilter(self):
        """Without this every other assertion here is vacuous."""
        self.assertGreater(
            len(self._survivors()), 100,
            "the fixture's titles and prose have stopped sharing a vocabulary, so the "
            "body prefilter rejects everything and this module measures nothing")

    # ---------------------------------------------------------------- the oracle

    def test_lazy_and_eager_produce_identical_output(self):
        """The whole safety argument. Compiling later must not link differently.

        'Eager' is reproduced exactly as the old loop did it: every body-prefilter
        survivor compiled before the line loop is entered.
        """
        agent._title_regex_cache.clear()
        lazy_result = agent._autolink({"path": "wiki/entities/subject-page.md"})
        lazy_text = self.p.read_text(encoding="utf-8")

        self.p.write_text(self.original, encoding="utf-8")
        agent._title_regex_cache.clear()
        for t in self._survivors():
            agent._build_title_regex(t)
        eager_result = agent._autolink({"path": "wiki/entities/subject-page.md"})
        eager_text = self.p.read_text(encoding="utf-8")

        self.assertEqual(lazy_text, eager_text,
                         "a lazily-compiled pass linked the page differently from an "
                         "eagerly-compiled one")
        self.assertEqual(lazy_result, eager_result)

    def test_it_still_links(self):
        """A gate so clever the autolinker stops working would pass every test above."""
        agent._title_regex_cache.clear()
        agent._autolink({"path": "wiki/entities/subject-page.md"})
        self.assertIn("](../entities/", self.p.read_text(encoding="utf-8"),
                      "the page came out with no links at all")

    # ---------------------------------------------------------------- the saving

    def test_most_candidate_titles_are_never_compiled(self):
        """Counted, not timed — wall-clock is flaky on someone else's disk, and the
        complexity is what regressed.

        This is the call-site assertion. Reverting the compile to the top of the title
        loop leaves every other test in the suite green, which is the shape CLAUDE.md
        records as un-applying itself.
        """
        agent._title_regex_cache.clear()
        agent._autolink({"path": "wiki/entities/subject-page.md"})
        compiled = len(agent._title_regex_cache)
        survivors = len(self._survivors())
        self.assertGreater(survivors, compiled,
                           "every body-prefilter survivor was compiled, so compilation "
                           "is eager again")
        self.assertLess(
            compiled, survivors * 0.75,
            f"only {survivors - compiled} of {survivors} compiles were skipped on a "
            f"small page; the per-line gate should reject far more than that")

    def test_a_title_that_reaches_no_line_is_not_compiled(self):
        """The direct statement of the rule, on one title rather than in aggregate."""
        text = self.p.read_text(encoding="utf-8")
        lines_lower = [ln.lower() for ln in text.split("\n")]
        body_words = sorted({w for w in re.findall(r"\w+", text.lower()) if len(w) > 4})

        # A pair of words both present in the BODY and never together on ONE line.
        # Found by checking every line, not just the first: the gate checks every line,
        # and a fixture that cannot reach the code it names proves nothing.
        pair = None
        for i, a in enumerate(body_words):
            for b in body_words[i + 1:]:
                if not any(a in ln and b in ln for ln in lines_lower):
                    pair = (a, b)
                    break
            if pair:
                break
        self.assertIsNotNone(
            pair, "every pair of body words co-occurs on some line — fixture too dense")

        title = f"{pair[0].capitalize()} {pair[1].capitalize()}"
        ent = agent.WIKI_DIR / "entities"
        (ent / f"{agent._slug_for(title)}.md").write_text(
            f'---\ntitle: "{title}"\ntype: entity\n---\n\n# {title}\n\n'
            f'## Overview\n\nA page.\n',
            encoding="utf-8")
        agent._title_map_cache = None
        agent._title_regex_cache.clear()
        agent._autolink({"path": "wiki/entities/subject-page.md"})

        # assertNotIn would print the whole cache — every compiled pattern, ~50KB.
        self.assertTrue(
            title not in agent._title_regex_cache,
            f"{title!r} has both its words in the body but never both on one line, so "
            f"the gate rejects every line and its pattern should never be built")
        # And the other half: it really was a candidate, or this proves nothing.
        self.assertIn(title, [t for t, _ in agent._build_title_map()],
                      "the title never entered the map, so the gate was never consulted")

    def test_a_cached_pattern_is_not_recompiled(self):
        """The cache hit is still taken at the top of the loop, where it is a dict get."""
        agent._title_regex_cache.clear()
        agent._autolink({"path": "wiki/entities/subject-page.md"})
        snapshot = dict(agent._title_regex_cache)
        self.assertTrue(snapshot, "nothing was compiled; fixture is not reaching the code")
        calls = []
        real = agent._title_alts
        agent._title_alts = lambda t: (calls.append(t), real(t))[1]
        self.addCleanup(setattr, agent, "_title_alts", real)
        agent._autolink({"path": "wiki/entities/subject-page.md"})
        self.assertEqual([], [c for c in calls if c in snapshot],
                         "an already-compiled title was compiled a second time")


if __name__ == "__main__":
    unittest.main()
