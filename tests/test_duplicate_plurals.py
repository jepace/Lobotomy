"""Singular/plural pairs are found, and a bad fold cannot become a false pair.

Asked for after a cleanup pass over the live wiki reported that it could not find any
singular/plural duplicates and concluded *"the Lobotomy tools can't list every page, so
the only way to find all the pairs is to read the wiki's filenames"* — and asked for shell
access to the jail to do it.

**The enumeration was never the gap.** `duplicate_page_groups` already walks every page,
and `wiki/index.md` already publishes the list to anything that can call `read_page`. What
was missing is in the matching rule: `_norm_title_key` lowercases, strips parentheticals
and legal suffixes, rejoins acronym letters and drops a leading "the", and does **no
stemming at all** — so "Tariff" and "Tariffs" are two unrelated strings that never shared
a group. A shell would not have made the tool any better at finding the next pair.

`_singular_title_key` is a SECOND key, deliberately not folded into `_norm_title_key`,
which also feeds `lookup_titles`' SIMILAR suggestion while an ingest is deciding where to
write. Naive `-s` stripping turns "Texas" into "texa"; a key that only ever asks a
question can afford that and a key steering a write cannot.

**The safety argument is that a bad fold is invisible unless it collides**, and that is
what most of this module checks. The scan groups titles that already exist and never
reports a group of one, so "United States" folding to "united state" costs nothing because
no page is called that. The residue is a genuine false pair — "Customs" the agency against
"Custom" the tradition — which is why the group is labelled `plural` instead of being
mixed in with the exact collisions, and why the report is still read by a human.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


class TheFoldTest(unittest.TestCase):
    """`_singular_title_key` on its own, where the endings are easiest to read."""

    def test_an_ordinary_plural_folds(self):
        for plural, singular in (("tariffs", "tariff"),
                                 ("sanctions", "sanction"),
                                 ("2026 elections", "2026 election")):
            with self.subTest(plural=plural):
                self.assertEqual(agent._singular_title_key(plural), singular)

    def test_ies_and_es_forms(self):
        for plural, singular in (("policies", "policy"),
                                 ("taxes", "tax"),
                                 ("churches", "church"),
                                 ("glasses", "glass")):
            with self.subTest(plural=plural):
                self.assertEqual(agent._singular_title_key(plural), singular)

    def test_words_that_only_look_plural_are_left_alone(self):
        """Folding one of these invents a word, and an invented word is what a false pair
        is made of. `glass` must survive while `glasses` still folds onto it."""
        for word in ("glass", "business", "congress",     # ss
                     "census", "campus", "status",        # us
                     "analysis", "crisis",                # is
                     "texas", "atlas",                    # as
                     "chaos"):                            # os
            with self.subTest(word=word):
                self.assertEqual(agent._singular_title_key(word), word)

    def test_only_the_last_word_is_folded(self):
        """The head noun is final in these titles. Folding every word multiplies the
        collisions without reaching more real pairs."""
        self.assertEqual(agent._singular_title_key("united states tariffs"),
                         "united states tariff")

    def test_a_short_word_is_left_alone(self):
        for word in ("its", "gas", "bus"):
            with self.subTest(word=word):
                self.assertEqual(agent._singular_title_key(word), word)

    def test_a_singular_is_unchanged(self):
        self.assertEqual(agent._singular_title_key("tariff"), "tariff")
        self.assertEqual(agent._singular_title_key(""), "")


class _Scan(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)

    def page(self, slug, title, d="entities"):
        self.w.page(f"{d}/{slug}.md", title=title, type="entity",
                    body=f"# {title}\n\n## Overview\n\nAbout {title}.\n")

    def groups(self):
        return agent.duplicate_page_groups()

    def group_for(self, key, match=None):
        """A group by key, optionally by rule.

        `match` is not optional decoration: an exact group and the plural group that
        spans it carry the SAME key — "Tariff"/"The Tariff" collide exactly on `tariff`,
        and `Tariffs` folds onto `tariff` too — so a lookup by key alone silently returns
        whichever sorted first. Asking for the rule is what makes the assertion mean
        something.
        """
        return next((g for g in self.groups()
                     if g["key"] == key and (match is None or g["match"] == match)), None)


class ThePairIsReportedTest(_Scan):
    def test_a_singular_and_plural_pair_is_found(self):
        """The reported gap, closed."""
        self.page("tariff", "Tariff")
        self.page("tariffs", "Tariffs")
        g = self.group_for("tariff", "plural")
        self.assertIsNotNone(g, f"no group for the pair; got {self.groups()}")
        self.assertEqual({p["title"] for p in g["pages"]}, {"Tariff", "Tariffs"})

    def test_it_is_labelled_plural_not_exact(self):
        """A report that cannot say which rule fired makes its strong findings read like
        its guesses."""
        self.page("tariff", "Tariff")
        self.page("tariffs", "Tariffs")
        self.assertEqual(self.group_for("tariff", "plural")["match"], "plural")

    def test_an_exact_collision_is_still_labelled_exact(self):
        self.page("pge-co", "Pacific Gas and Electric Company")
        self.page("pge", "Pacific Gas & Electric")
        g = self.group_for("pacific gas and electric")
        self.assertIsNotNone(g, f"the exact collision stopped being found: {self.groups()}")
        self.assertEqual(g["match"], "exact")

    def test_exact_groups_sort_before_plural_ones(self):
        """Confidence order. A doubtful pair at the top discounts the whole report."""
        self.page("tariff", "Tariff")
        self.page("tariffs", "Tariffs")
        self.page("pge-co", "Pacific Gas and Electric Company")
        self.page("pge", "Pacific Gas & Electric")
        kinds = [g["match"] for g in self.groups()]
        self.assertEqual(kinds, sorted(kinds, key=lambda m: m != "exact"))
        self.assertEqual(kinds[0], "exact")


class ABadFoldCannotBecomeAPairTest(_Scan):
    """The safety argument, which is what makes the weak key acceptable at all."""

    def test_a_lone_page_whose_fold_invents_a_word_is_not_reported(self):
        """"United States" folds to "united state" and nothing is called that, so the
        bad fold is never seen. This is why the rule does not need to be right, only
        harmless when it is wrong."""
        self.page("united-states", "United States")
        self.page("philippines", "Philippines")
        self.page("tariff", "Tariff")
        self.assertEqual(self.groups(), [],
                         "a fold with no partner was reported as a duplicate")

    def test_a_protected_ending_does_not_pair_with_its_stem(self):
        """"Census" must not pair with a page called "Censu" — and more usefully, two
        real pages ending in `ss`/`us`/`is` must not be dragged together."""
        self.page("census", "Census")
        self.page("campus", "Campus")
        self.page("analysis", "Analysis")
        self.assertEqual(self.groups(), [])

    def test_the_source_directory_is_still_excluded(self):
        """Source pages are one-per-ingest and share wording constantly; the plural pass
        must not reintroduce them."""
        self.w.page("sources/a-2026-tariff.md", title="Tariff", type="source",
                    body="# Tariff\n\n## Claims\n\n- x\n")
        self.w.page("sources/b-2026-tariffs.md", title="Tariffs", type="source",
                    body="# Tariffs\n\n## Claims\n\n- y\n")
        self.assertEqual(self.groups(), [])


class ItDoesNotRestateTheExactGroupsTest(_Scan):
    def test_an_exact_group_alone_produces_no_plural_group(self):
        """Both titles fold to the same singular key, but they already shared an exact
        key — so the fold brings nothing together and `len(keys) > 1` is false."""
        self.page("pge-co", "Pacific Gas and Electric Company")
        self.page("pge", "Pacific Gas & Electric")
        self.assertEqual([g["match"] for g in self.groups()], ["exact"])

    def test_a_plural_group_carries_every_page_from_both_keys(self):
        """Three spellings across two keys, and the two groups OVERLAP on purpose.

        "Tariff" and "The Tariff" share an exact key, "Tariffs" folds onto it, so the
        report carries both an exact group of two and a plural group of three — the same
        key on each, told apart by `match`. The overlap is the point: the decision is
        "which of these three survives", and a plural group listing only the odd one out
        would make the reader assemble that view by hand.
        """
        self.page("tariff", "Tariff")
        self.page("the-tariff", "The Tariff")        # same exact key as "Tariff"
        self.page("tariffs", "Tariffs")
        exact = self.group_for("tariff", "exact")
        plural = self.group_for("tariff", "plural")
        self.assertIsNotNone(exact)
        self.assertIsNotNone(plural, f"the fold found nothing: {self.groups()}")
        self.assertEqual(len(exact["pages"]), 2)
        self.assertEqual({p["title"] for p in plural["pages"]},
                         {"Tariff", "The Tariff", "Tariffs"})


class TheIngestSuggestionIsUnchangedTest(unittest.TestCase):
    """`_norm_title_key` feeds `lookup_titles`' SIMILAR note while an ingest decides where
    to write. The plural fold is deliberately NOT in it, and this is the assertion that
    says so — moving the fold into that key would be the easy, wrong change."""

    def test_the_strong_key_still_does_no_stemming(self):
        self.assertNotEqual(agent._norm_title_key("Tariffs"),
                            agent._norm_title_key("Tariff"))

    def test_the_strong_key_still_collapses_spellings(self):
        self.assertEqual(agent._norm_title_key("Pacific Gas & Electric Co."),
                         agent._norm_title_key("Pacific Gas and Electric Company"))


if __name__ == "__main__":
    unittest.main()
