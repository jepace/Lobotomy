"""`lookup_titles` names the dated sibling of a name, where the wiki holds one.

Reported after a curation client split a general page from a dated one:

    The cleaner just moved a ton of stuff from midterm elections to 2026 midterm
    elections. One is the concept, the other is what happened. If I ingest another
    article about 2026 midterm election results and fallout, will it go back to the
    general page?

**Measured before anything was written, and it did.** The split itself is sound and
stable: `_resolve_page` sends each exact name to its own page and `duplicate_page_groups`
does not group the pair, both deliberately, because merging them would be wrong. What was
missing is that nothing ever told the MODEL both pages existed — `lookup_titles` routed
"Midterm Elections" to the concept page, never mentioned the dated one, and closed with
*"This answer is exact and covers aliases — do not call search_wiki to double-check it."*
That last clause is why the omission is worse than silence: the one reply that could have
named the pair also forbids looking for it.

So the hint goes on the row, which is where the model decides where to write, and it is a
**report rather than a refusal** — which of the two a paragraph belongs to is a judgement
about the material, so there is no move to name (principle 4) and a guard would have no
escape hatch. `append_section`'s duplicate-name note has the same shape for the same
reason.

What this module is really about, in three properties:

- **Both directions**, because both arrive: a list naming the general subject while the
  event has its own page, and one naming the event while the general page exists.
- **A year in the MIDDLE is part of the name.** "Treaty of 1818 Boundary Commission" must
  not be related to a "Treaty of Boundary Commission", and a bare "2026" must not reduce
  to the empty key, which would match every untitled thing. `NotADateTest`.
- **It must not cry wolf**, the constraint every report in this project is built around:
  an ordinary page with no dated sibling gets no note and no legend. `QuietTest`.

The remaining gap is stated rather than hidden: a VARIANT name ("2026 Midterms") resolves
to no page at all and gets no hint, because relating it to "2026 Midterm Elections" needs
stemming that would cry wolf. That is what `set_page_fields`' aliases are for, and
`tests/test_set_page_fields.py` pins the pair working together.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


class UndatedTitleTest(unittest.TestCase):
    """The key itself, with no wiki involved."""

    def test_a_leading_year_is_stripped(self):
        self.assertEqual(agent._undated_title("2026 Midterm Elections"), "Midterm Elections")

    def test_a_trailing_year_is_stripped(self):
        self.assertEqual(agent._undated_title("Midterm Elections 2026"), "Midterm Elections")

    def test_punctuation_joining_the_year_comes_off_with_it(self):
        for t in ("2026-Midterm Elections", "2026: Midterm Elections",
                  "Midterm Elections, 2026", "Midterm Elections \u2014 2026"):
            with self.subTest(t=t):
                self.assertEqual(agent._undated_title(t), "Midterm Elections")

    def test_a_nineteenth_or_twentieth_century_year_counts(self):
        self.assertEqual(agent._undated_title("1918 Flu Pandemic"), "Flu Pandemic")


class NotADateTest(unittest.TestCase):
    def test_an_undated_title_yields_nothing(self):
        self.assertEqual(agent._undated_title("Midterm Elections"), "")

    def test_a_year_in_the_middle_belongs_to_the_name(self):
        """Stripping it would relate this to a 'Treaty of Boundary Commission'."""
        self.assertEqual(agent._undated_title("Treaty of 1818 Boundary Commission"), "")

    def test_a_bare_year_is_not_a_dated_anything(self):
        """It would reduce to the empty key, which matches every untitled page."""
        for t in ("2026", "2026 ", " 1999"):
            with self.subTest(t=t):
                self.assertEqual(agent._undated_title(t), "")

    def test_a_parenthetical_disambiguator_is_not_a_date(self):
        self.assertEqual(agent._undated_title("Lost (TV series)"), "")

    def test_a_number_that_is_not_a_year_is_left_alone(self):
        self.assertEqual(agent._undated_title("Area 51 Facility"), "")


class _Wiki(unittest.TestCase):
    def setUp(self):
        self._tw = TempWiki()
        self.w = self._tw.__enter__()
        self.addCleanup(self._tw.__exit__, None, None, None)

    def page(self, rel, title, type="entity", body=None, **kw):
        self.w.page(rel, title=title, type=type,
                    body=body or f"# {title}\n\n## Overview\n\nText about {title}.\n", **kw)

    def lookup(self, *names):
        agent._title_map_cache = None
        agent.init_session()
        return agent._lookup_titles({"names": list(names)})


class BothDirectionsTest(_Wiki):
    def setUp(self):
        super().setUp()
        self.page("concepts/midterm-elections.md", "Midterm Elections", type="concept",
                  body="# Midterm Elections\n\n## Definition\n\nElections held midway.\n")
        self.page("entities/2026-midterm-elections.md", "2026 Midterm Elections")

    def test_the_general_name_is_told_about_the_dated_page(self):
        out = self.lookup("Midterm Elections")
        self.assertIn("ALSO EXISTS, dated:", out)
        self.assertIn("wiki/entities/2026-midterm-elections.md", out)

    def test_the_dated_name_is_told_about_the_general_page(self):
        out = self.lookup("2026 Midterm Elections")
        self.assertIn("ALSO EXISTS, dated:", out)
        self.assertIn("wiki/concepts/midterm-elections.md", out)

    def test_the_row_still_routes_to_its_own_page(self):
        """The hint is an ADDITION to the row, not a replacement for it: the resolver's
        answer is still correct and is still what the model is told to update."""
        out = self.lookup("Midterm Elections")
        self.assertIn("- Midterm Elections \u2192 wiki/concepts/midterm-elections.md", out)

    def test_a_page_is_not_reported_as_its_own_sibling(self):
        """Every dated page is in the index under its own undated key; without excluding
        the row's own page, each would report itself."""
        out = self.lookup("2026 Midterm Elections")
        self.assertEqual(out.count("wiki/entities/2026-midterm-elections.md"), 1, out)

    def test_the_legend_says_these_are_two_subjects_not_a_duplicate(self):
        out = self.lookup("Midterm Elections")
        self.assertIn("two subjects, not a duplicate", out)
        self.assertIn("do NOT merge them", out)

    def test_the_legend_says_which_is_which(self):
        """A hint that names a pair and not the test for choosing between them leaves the
        model exactly where it was."""
        out = self.lookup("Midterm Elections")
        self.assertIn("DATED page", out)
        self.assertIn("in general", out)

    def test_a_CREATE_row_gets_the_hint_too(self):
        """A name with no page of its own is the likelier case, not the rarer one: the
        model is about to call create_file, and a dated sibling is the reason not to."""
        self.page("entities/2026-irkutsk-plague-outbreak.md", "2026 Irkutsk Plague Outbreak")
        out = self.lookup("Irkutsk Plague Outbreak")
        self.assertIn("CREATE (1)", out)
        self.assertIn("ALSO EXISTS, dated:", out)
        self.assertIn("wiki/entities/2026-irkutsk-plague-outbreak.md", out)


class QuietTest(_Wiki):
    """The not-crying-wolf half. A report that fires on ordinary pages is one nobody
    reads, which is the constraint `bleeding_titles.py` and `page_report.py` are both
    built around."""

    def setUp(self):
        super().setUp()
        self.page("entities/acme-corp.md", "Acme Corp")
        self.page("entities/2026-midterm-elections.md", "2026 Midterm Elections")

    def test_a_page_with_no_dated_sibling_gets_no_note(self):
        out = self.lookup("Acme Corp")
        self.assertNotIn("ALSO EXISTS", out)

    def test_the_legend_is_absent_when_nothing_fired(self):
        """It costs tokens on every round of every ingest otherwise."""
        self.assertNotIn("two subjects, not a duplicate", self.lookup("Acme Corp"))

    def test_a_dated_page_with_no_general_page_gets_no_note(self):
        """Most event pages have no general sibling, so this is the common case."""
        out = self.lookup("2026 Midterm Elections")
        self.assertNotIn("ALSO EXISTS", out)

    def test_a_year_in_the_middle_relates_nothing(self):
        self.page("entities/treaty-of-boundary-commission.md", "Treaty of Boundary Commission")
        self.page("entities/treaty-of-1818-boundary-commission.md",
                  "Treaty of 1818 Boundary Commission")
        self.assertNotIn("ALSO EXISTS", self.lookup("Treaty of Boundary Commission"))


class AliasesCountTest(_Wiki):
    """The index is built from the title map, so an ALIAS carrying the year is a dated
    sibling too — which is the shape a page gets when somebody adds the variant names
    rather than creating a second page."""

    def test_a_dated_alias_is_found(self):
        self.page("concepts/tariffs.md", "Tariffs", type="concept")
        self.page("entities/trade-war.md", "Trade War",
                  aliases=["2026 Tariffs"])
        out = self.lookup("Tariffs")
        self.assertIn("ALSO EXISTS, dated:", out)
        self.assertIn("wiki/entities/trade-war.md", out)


class TheResolverIsUnchangedTest(_Wiki):
    """The pair must stay TWO pages. This hint exists because the alternative — relating
    the names in `_norm_title_key` — would route one to the other and invite a merge."""

    def setUp(self):
        super().setUp()
        self.page("concepts/midterm-elections.md", "Midterm Elections", type="concept")
        self.page("entities/2026-midterm-elections.md", "2026 Midterm Elections")

    def test_each_exact_name_resolves_to_its_own_page(self):
        agent._title_map_cache = None
        by_key = {t.lower(): r for t, r in agent._build_title_map()}
        self.assertEqual(agent._resolve_page("Midterm Elections", by_key),
                         "concepts/midterm-elections.md")
        self.assertEqual(agent._resolve_page("2026 Midterm Elections", by_key),
                         "entities/2026-midterm-elections.md")

    def test_the_duplicate_report_does_not_group_them(self):
        """A genuine duplicate is planted as well, because `assertNotIn` over an EMPTY
        report passes whatever the code does — the fixture has to reach the scan before
        its silence about this pair means anything."""
        self.page("entities/acme-co.md", "Acme Co.")
        self.page("entities/acme-company.md", "Acme Company")
        agent._title_map_cache = None
        groups = agent.duplicate_page_groups()
        flat = [str(p) for g in groups for p in g.get("pages", [])]
        self.assertTrue(any("acme" in f for f in flat),
                        "the fixture did not reach the scan: no group at all was found")
        self.assertNotIn("midterm", " ".join(flat),
                         "the general and dated pages were grouped as duplicates")


if __name__ == "__main__":
    unittest.main()
