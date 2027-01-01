"""A source page's lookup lists are read one way, whatever shape the model wrote them in.

Reported as *"the concept list generated at ingest is lower case again"* — and **the guard
was there, it just could not see the list.** Three places read `## Entities` / `## Concepts`
and each had its own idea of what a row is, all three matching `-`, `*` or `+` and nothing
else:

    create_file's lowercase check   the refusal the report is about
    _listed_names                   what done() demands pages for, and the progress counter
    sort_lookup_lists               the alphabetizing

Measured on the four shapes a model actually writes, before changing anything:

    bullet list            refused=True
    numbered list          refused=False      <-- invisible
    bare lines, no marker  refused=False      <-- invisible
    table rows             refused=False      <-- invisible

So a list written `1. climate policy` was checked by nothing, demanded pages from nothing,
and sorted by nothing — and a source page is immutable once written, so the lowercase list
is permanent. **This is `_TL_BULLET_RE`'s lesson in the other half of the file**: reading a
list and writing one are different jobs, so the reader has to accept every shape the list
arrives in, because anything it does not match is filed as prose and goes not merely
unsorted but unchecked.

**And it came back, one level up: the ROWS were unified and the SECTION match was not.**
Reported again as *"The concepts list is lower case again, at least for one sources page"*.
The reader interpolated the literal name into a pattern with no IGNORECASE and no tolerance
for trailing punctuation or emphasis, so `## concepts`, `## Concepts:` and `## **Concepts**`
matched nothing at all — while `sort_lookup_lists`, asking
`_norm_heading(...) in _LOOKUP_LIST_SECTIONS`, saw every one of them. Two readers of one
thing, disagreeing about what the thing IS rather than what a row is.

**The correlation is what makes that the reported shape rather than a theoretical one**: a
model that lowercases every name in the list is the same model that writes the HEADING
lowercase, so the variant most likely to carry the defect was the variant the check could
not see. `HeadingShapeTest` is that half, and `TwoReadersAgreeTest` pins the property
underneath it — whatever heading `sort_lookup_lists` treats as a lookup list, this reader
must treat as one too, because the alternative is the state this bug was twice.

**And the heading was NOT what the reported page had — it was `## Concepts`, canonical.**
The real cause is in `PooledRatioTest`: the majority test pooled the two lists, and on
`los-angeles-times-2026-california-housing.md` the `## Entities` list held 22 properly
capitalised names while `## Concepts` held 7, every one lowercase. **7 of 29 is not a
majority**, so nothing fired and the page is immutable. That is structural rather than
unlucky — an Entities list is people and organisations, capitalised by nature, while a
Concepts list is common nouns, which is exactly what the model lowercases — so the
capitalised list OUTVOTES the lowercased one nearly every time, and the check was
near-incapable of firing on the commonest case. The ratio is per section now, and the
refusal names which list.

The other half is not crying wolf, which is what `NotCryingWolfTest` is for: a properly
capitalised list in any shape must go straight through, an introductory sentence above the
bullets must not be counted as a row, and "bell hooks" must still be allowed to be
lowercase.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent

HEAD = "## Summary\n\nThe article.\n\n## Claims\n\n- A claim.\n\n"
LOWER = ["climate policy", "carbon tax", "emissions trading", "net zero"]
PROPER = ["Climate Policy", "Carbon Tax", "Emissions Trading", "Net Zero"]


def bullets(names):
    return "".join(f"- {n}\n" for n in names)


def numbered(names):
    return "".join(f"{i + 1}. {n}\n" for i, n in enumerate(names))


def table(names):
    return "| Name | Why |\n|---|---|\n" + "".join(f"| {n} | it appears |\n" for n in names)


def bare(names):
    return "".join(f"{n}\n" for n in names)


def page(entities, concepts="- Another Concept\n"):
    return HEAD + "## Entities\n\n" + entities + "\n## Concepts\n\n" + concepts


class RowReaderTest(unittest.TestCase):
    def test_bullets(self):
        self.assertEqual(agent.lookup_list_rows(page(bullets(PROPER), "")),
                         PROPER)

    def test_asterisk_and_plus_markers(self):
        body = page("* Climate Policy\n+ Carbon Tax\n", "")
        self.assertEqual(agent.lookup_list_rows(body), ["Climate Policy", "Carbon Tax"])

    def test_a_numbered_list(self):
        self.assertEqual(agent.lookup_list_rows(page(numbered(PROPER), "")), PROPER)

    def test_a_numbered_list_with_parentheses(self):
        body = page("1) Climate Policy\n2) Carbon Tax\n", "")
        self.assertEqual(agent.lookup_list_rows(body), ["Climate Policy", "Carbon Tax"])

    def test_a_table_takes_the_first_cell(self):
        self.assertEqual(agent.lookup_list_rows(page(table(PROPER), "")), PROPER)

    def test_a_tables_header_and_separator_are_not_rows(self):
        rows = agent.lookup_list_rows(page(table(PROPER), ""))
        self.assertNotIn("Name", rows)
        self.assertFalse([r for r in rows if set(r) <= set("-: ")])

    def test_bare_lines_when_nothing_is_marked(self):
        self.assertEqual(agent.lookup_list_rows(page(bare(PROPER), "")), PROPER)

    def test_both_sections_are_read(self):
        rows = agent.lookup_list_rows(page(bullets(["Alpha"]), "- Beta\n"))
        self.assertEqual(rows, ["Alpha", "Beta"])

    def test_a_link_is_flattened_and_bold_is_stripped(self):
        """A re-ingested source page is already autolinked, and the model likes a bold
        label — both would otherwise read as part of the name."""
        body = page("- [Climate Policy](../concepts/climate-policy.md)\n"
                    "- **Carbon Tax**\n", "")
        self.assertEqual(agent.lookup_list_rows(body), ["Climate Policy", "Carbon Tax"])

    def test_an_empty_or_absent_section_is_no_rows(self):
        self.assertEqual(agent.lookup_list_rows("## Summary\n\nx\n"), [])
        self.assertEqual(agent.lookup_list_rows(page("", "")), [])

    def test_rows_stop_at_the_next_heading(self):
        body = (HEAD + "## Entities\n\n- Climate Policy\n\n## Quotes\n\n- Not an entity\n")
        self.assertEqual(agent.lookup_list_rows(body), ["Climate Policy"])

    def test_a_bare_line_is_ignored_when_the_section_has_marked_rows(self):
        """With bullets present an unmarked line is an introduction or a continuation.
        Counting it is what would make the lowercase check cry wolf on
        "the following entities appear:"."""
        body = page("the following entities appear in this article:\n\n"
                    + bullets(PROPER), "")
        self.assertEqual(agent.lookup_list_rows(body), PROPER)

    def test_a_long_bare_line_is_prose(self):
        """The length cap is `_is_lookup_row`'s discriminator: a name is short, a sentence
        is not. Without it a section written as a paragraph reports its sentences as
        names."""
        long_line = ("This article discusses a number of climate-related policy "
                     "instruments and their effects on emissions over time.")
        self.assertGreater(len(long_line), 80)
        self.assertEqual(agent.lookup_list_rows(page(long_line + "\n", "")), [])


class OneReaderTest(unittest.TestCase):
    """The point of the change: the rows `create_file` refuses over are exactly the rows
    `done()` will demand pages for. Three independent patterns is how the write path could
    be satisfied by a list the completeness check could not see."""

    def test_there_is_one_parser(self):
        """Two entry points — `lookup_list_rows` flat, `lookup_list_sections` grouped — but
        only ONE thing that parses these sections. The pattern is named once and used once;
        a second use is a second reader, which is the bug this module exists for, twice."""
        src = Path(agent.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("_LOOKUP_SECTION_SPLIT_RE"), 2,
                         "the lookup-list pattern is read in more than one place")

    def test_the_flat_view_does_not_parse_for_itself(self):
        """Only the sorter may still carry its own row pattern, and its docstring says so."""
        import inspect
        self.assertIn("lookup_list_sections(", inspect.getsource(agent.lookup_list_rows))

    def test_every_reader_uses_one_of_the_two_views(self):
        src = Path(agent.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("lookup_list_rows(") + src.count("lookup_list_sections("),
                         5, "a reader of these lists is not going through a shared view")

    def test_listed_names_sees_a_numbered_list(self):
        with TempWiki() as w:
            w.page("sources/x-2026-y.md", title="A Source 2026", type="source",
                   body=page(numbered(PROPER), "1. Another Concept\n"))
            agent.init_session(inbox_path="raw/x.md")
            agent._ctx()._current_source_page = "sources/x-2026-y.md"
            self.assertEqual(agent._listed_names(agent._ctx()),
                             PROPER + ["Another Concept"])

    def test_listed_names_sees_a_table(self):
        with TempWiki() as w:
            w.page("sources/x-2026-y.md", title="A Source 2026", type="source",
                   body=page(table(PROPER), "- Another Concept\n"))
            agent.init_session(inbox_path="raw/x.md")
            agent._ctx()._current_source_page = "sources/x-2026-y.md"
            self.assertEqual(agent._listed_names(agent._ctx()),
                             PROPER + ["Another Concept"])

    def test_listed_names_still_dedupes(self):
        with TempWiki() as w:
            w.page("sources/x-2026-y.md", title="A Source 2026", type="source",
                   body=page("- Climate Policy\n- climate policy\n", "- Climate Policy\n"))
            agent.init_session(inbox_path="raw/x.md")
            agent._ctx()._current_source_page = "sources/x-2026-y.md"
            self.assertEqual(agent._listed_names(agent._ctx()), ["Climate Policy"])


class CreateFileRefusesTest(unittest.TestCase):
    """Through the real tool, in every shape — the reported bug is a refusal that did not
    happen, so the only assertion that proves anything is the refusal itself."""

    def _create(self, body):
        with TempWiki():
            agent.init_session(inbox_path="raw/x.md")
            return agent.TOOL_FNS["create_file"]({
                "path": "wiki/sources/x-2026-y.md", "title": "A Source 2026",
                "type": "source", "body": body,
            })

    def test_a_lowercase_bullet_list_is_refused(self):
        out = self._create(page(bullets(LOWER), "- another concept\n"))
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)

    def test_a_lowercase_numbered_list_is_refused(self):
        out = self._create(page(numbered(LOWER), "1. another concept\n"))
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)

    def test_a_lowercase_table_is_refused(self):
        out = self._create(page(table(LOWER), "| Name | Why |\n|---|---|\n"
                                              "| another concept | x |\n"))
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)

    def test_lowercase_bare_lines_are_refused(self):
        out = self._create(page(bare(LOWER), "another concept\n"))
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)

    def test_the_refusal_names_a_move_that_works(self):
        """Principle 4, and the only version of this assertion worth having: follow the
        refusal's instruction and assert the page is accepted."""
        out = self._create(page(numbered(LOWER), "1. another concept\n"))
        self.assertIn("as a human would read it aloud", out)
        ok = self._create(page(numbered(PROPER), "1. Another Concept\n"))
        self.assertFalse(ok.startswith("Error"), ok)

    def test_the_page_is_not_written(self):
        """A source page cannot be edited afterwards, so a refusal that still wrote the
        file would be worse than no refusal."""
        with TempWiki() as w:
            agent.init_session(inbox_path="raw/x.md")
            agent.TOOL_FNS["create_file"]({
                "path": "wiki/sources/x-2026-y.md", "title": "A Source 2026",
                "type": "source", "body": page(numbered(LOWER), "1. another concept\n"),
            })
            self.assertFalse((w.wiki / "sources" / "x-2026-y.md").exists())


class NotCryingWolfTest(unittest.TestCase):
    """Widening what counts as a row widens what can be falsely refused, and a refusal
    costs a full round at `max_rpm: 1`. Each of these must go straight through."""

    def _create(self, body):
        with TempWiki():
            agent.init_session(inbox_path="raw/x.md")
            return agent.TOOL_FNS["create_file"]({
                "path": "wiki/sources/x-2026-y.md", "title": "A Source 2026",
                "type": "source", "body": body,
            })

    def test_a_proper_list_in_every_shape_is_accepted(self):
        for label, rows in (("bullets", bullets(PROPER)),
                            ("numbered", numbered(PROPER)),
                            ("table", table(PROPER)),
                            ("bare", bare(PROPER))):
            with self.subTest(shape=label):
                out = self._create(page(rows, "- Another Concept\n"))
                self.assertFalse(out.startswith("Error"), f"{label}: {out}")

    def test_an_introductory_sentence_is_not_a_row(self):
        out = self._create(page("the following entities appear in this article:\n\n"
                                + bullets(PROPER), "- Another Concept\n"))
        self.assertFalse(out.startswith("Error"), out)

    def test_a_genuinely_lowercase_name_is_still_allowed(self):
        out = self._create(page("- bell hooks\n- Harvard University\n"
                                "- Gloria Watkins\n- Yale University\n",
                                "- Feminist Theory\n"))
        self.assertFalse(out.startswith("Error"), out)

    def test_a_table_header_does_not_count_toward_the_ratio(self):
        """"Name" is capitalised, so counting the header would make a lowercase table
        look like half-and-half and slip under the majority test."""
        rows = agent.lookup_list_rows(page(table(LOWER), ""))
        self.assertEqual(rows, LOWER)


class SorterGapIsStatedTest(unittest.TestCase):
    """The sorter is deliberately left bullet-only — sorting `1.` rows means renumbering
    and a table has a header that must stay on top. A stated gap, not a silent one."""

    def test_bullets_are_still_sorted(self):
        body = page("- Carbon Tax\n- Alpha Policy\n", "")
        out = agent.sort_lookup_lists(body)
        self.assertLess(out.index("Alpha Policy"), out.index("Carbon Tax"))

    def test_a_numbered_list_is_left_alone(self):
        body = page("1. Carbon Tax\n2. Alpha Policy\n", "")
        self.assertEqual(agent.sort_lookup_lists(body), body)

    def test_the_gap_is_documented(self):
        self.assertIn("Stated gap", agent.sort_lookup_lists.__doc__)

    def test_the_schema_asks_for_bullets(self):
        text = (Path(__file__).resolve().parent.parent / "LOBOTOMY.md").read_text()
        self.assertIn("one name per row", text)


class HeadingShapeTest(unittest.TestCase):
    """Which heading IS the lookup list — the second half of the same bug."""

    def _rows(self, heading):
        return agent.lookup_list_rows(
            HEAD + heading + "\n\n" + bullets(LOWER) + "\n## Sources\n\n- x\n")

    def test_the_canonical_heading_still_works(self):
        self.assertEqual(len(self._rows("## Concepts")), len(LOWER))

    def test_a_lowercase_heading_is_the_same_section(self):
        """The reported shape, and the one most correlated with the defect: the model that
        lowercases the names lowercases the heading."""
        self.assertEqual(len(self._rows("## concepts")), len(LOWER))

    def test_a_trailing_colon_is_the_same_section(self):
        self.assertEqual(len(self._rows("## Concepts:")), len(LOWER))

    def test_emphasis_is_the_same_section(self):
        self.assertEqual(len(self._rows("## **Concepts**")), len(LOWER))

    def test_any_heading_level_is_read(self):
        for h in ("# Concepts", "### Concepts", "#### Concepts"):
            with self.subTest(heading=h):
                self.assertEqual(len(self._rows(h)), len(LOWER))

    def test_a_heading_written_without_a_space_is_read(self):
        self.assertEqual(len(self._rows("##Concepts")), len(LOWER))

    def test_an_unrelated_section_is_never_the_list(self):
        """The not-crying-wolf half: widening which headings count widens what can be
        falsely refused, and `## Claims` is full sentences."""
        for h in ("## Claims", "## Overview", "## Summary", "## Sources"):
            with self.subTest(heading=h):
                self.assertEqual(self._rows(h), [])

    def test_a_following_section_does_not_bleed_into_the_list(self):
        """Including one whose heading is written without a space — if the terminator does
        not recognise the same shapes the opener does, `## Claims`' sentences are read as
        names."""
        body = (HEAD + "## concepts\n\n" + bullets(LOWER)
                + "##Claims\n\n- A full sentence which is prose and not a name.\n")
        rows = agent.lookup_list_rows(body)
        self.assertEqual(rows, LOWER)

    def test_the_lowercase_heading_is_refused_end_to_end(self):
        """The reported bug is a refusal that did not happen, so the refusal is the only
        assertion that proves anything."""
        with TempWiki():
            agent.init_session(inbox_path="raw/x.md")
            out = agent.TOOL_FNS["create_file"]({
                "path": "wiki/sources/x-2026-y.md", "title": "A Source 2026",
                "type": "source",
                "body": HEAD + "## Entities\n\n" + bullets(LOWER)
                        + "\n## concepts\n\n- another concept\n",
            })
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)


class TwoReadersAgreeTest(unittest.TestCase):
    """The property the fix is, rather than the shapes it happens to cover."""

    HEADINGS = ("## Concepts", "## concepts", "## CONCEPTS", "## Concepts:",
                "## **Concepts**", "## Entities", "## entities", "## Entities.",
                "### Concepts", "##Concepts", "## Claims", "## Overview",
                "## Key Concepts", "## Entities and Concepts", "## Sources")

    def test_the_sorter_and_the_reader_pick_the_same_sections(self):
        for h in self.HEADINGS:
            with self.subTest(heading=h):
                sorter = (agent._norm_heading(h.lstrip("#").strip())
                          in agent._LOOKUP_LIST_SECTIONS)
                reader = bool(agent.lookup_list_rows(
                    HEAD + h + "\n\n" + bullets(PROPER) + "\n"))
                self.assertEqual(
                    sorter, reader,
                    f"{h!r}: sort_lookup_lists says {sorter}, lookup_list_rows says "
                    f"{reader} — two readers disagreeing about which section is the "
                    f"lookup list is the bug this module exists for, twice over")

    def test_the_section_names_are_not_spelled_twice(self):
        """One list, asked by one function. A second spelling is how the two drifted."""
        import inspect
        src = inspect.getsource(agent.lookup_list_sections)
        self.assertIn("_LOOKUP_LIST_SECTIONS", src)
        for literal in ('"Entities"', '"Concepts"', "'Entities'", "'Concepts'"):
            self.assertNotIn(literal, src,
                             f"{literal} is spelled inside lookup_list_sections; the "
                             f"names belong to _LOOKUP_LIST_SECTIONS alone")


class StatedGapTest(unittest.TestCase):
    """What is deliberately still not matched, so it is a stated gap and not a silent one."""

    def test_a_qualified_heading_is_not_the_list(self):
        """`## Key Concepts` and `## Entities and Concepts` are read by NEITHER reader.
        Widening to them is a separate judgement with its own crying-wolf risk, and
        LOBOTOMY.md asks for the exact headings — so they are left out together rather
        than in one reader only, which is the state this module exists to prevent."""
        for h in ("## Key Concepts", "## Entities and Concepts", "## Concepts Covered"):
            with self.subTest(heading=h):
                self.assertEqual(
                    agent.lookup_list_rows(HEAD + h + "\n\n" + bullets(LOWER)), [])


class PooledRatioTest(unittest.TestCase):
    """The real cause of the second report: the two lists voted together.

    `wiki/sources/los-angeles-times-2026-california-housing.md` — 22 capitalised entities,
    7 lowercase concepts, no refusal. The fixture is that page's own lists.
    """

    ENTITIES = ["Align Real Estate", "Ben Metcalf", "Betsy Nash", "Daniel Lurie",
                "Darel Chapman", "Erin Roach", "Francesca Maglione", "Gavin Newsom",
                "Greer Stone", "Igor Yusufov", "Jennifer Wise", "Josh Sisco",
                "Marina Community Assn", "Meta Platforms Inc", "N17 Development",
                "Oisin Heneghan", "Rob Bonta", "Sam Liccardo", "Scott Bessent",
                "Scott Wiener", "Trammell Crow", "Vitaly Yusufov"]
    CONCEPTS = ["abundance movement", "affordable housing", "artificial intelligence",
                "builder's remedy", "housing crisis", "real estate development",
                "zoning laws"]

    def _body(self, entities=None, concepts=None):
        return (HEAD + "## Entities\n\n" + bullets(entities or self.ENTITIES)
                + "\n## Concepts\n\n" + bullets(concepts or self.CONCEPTS)
                + "\n## Context\nSome context.\n")

    def _create(self, body):
        with TempWiki():
            agent.init_session(inbox_path="raw/x.md")
            return agent.TOOL_FNS["create_file"]({
                "path": "wiki/sources/los-angeles-times-2026-california-housing.md",
                "title": "California Is Forcing Wealthy Enclaves To Make Room For Housing",
                "type": "source", "body": body,
            })

    def test_the_fixture_is_not_a_majority_when_pooled(self):
        """Without this the test could pass on a fixture that the OLD code would also have
        refused, proving nothing about the reported page."""
        rows = agent.lookup_list_rows(self._body())
        alpha = [r for r in rows if any(c.isalpha() for c in r)]
        lower = [r for r in alpha if r == r.lower()]
        self.assertFalse(len(lower) * 2 > len(alpha),
                         "fixture IS a pooled majority, so it does not reproduce the bug")

    def test_a_lowercase_concepts_list_is_refused_despite_capitalised_entities(self):
        out = self._create(self._body())
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("lowercase", out)

    def test_the_refusal_names_which_list(self):
        """'the ## Entities / ## Concepts lists' left the model to work out which one it
        had got wrong, on a page where one of them was correct."""
        out = self._create(self._body())
        self.assertIn("## Concepts", out)
        self.assertNotIn("## Entities", out)

    def test_a_lowercase_entities_list_is_refused_despite_capitalised_concepts(self):
        """The mirror, so the fix is not keyed on one section's name."""
        out = self._create(self._body(entities=[e.lower() for e in self.ENTITIES],
                                      concepts=[c.title() for c in self.CONCEPTS]))
        self.assertTrue(out.startswith("Error"), out)
        self.assertIn("## Entities", out)

    def test_both_lists_wrong_are_both_named(self):
        """Principle 3: a refusal names every problem, not the first one found."""
        out = self._create(self._body(entities=[e.lower() for e in self.ENTITIES]))
        self.assertIn("## Entities", out)
        self.assertIn("## Concepts", out)

    def test_both_lists_right_is_accepted(self):
        out = self._create(self._body(concepts=[c.title() for c in self.CONCEPTS]))
        self.assertFalse(out.startswith("Error"), out)

    def test_the_flat_view_still_flattens_the_grouped_one(self):
        """_listed_names wants every name and does not care which list it came from, so
        the two views must not drift."""
        body = self._body()
        self.assertEqual(
            agent.lookup_list_rows(body),
            [r for _, rows in agent.lookup_list_sections(body) for r in rows])

    def test_the_sections_come_back_named_and_in_page_order(self):
        secs = agent.lookup_list_sections(self._body())
        self.assertEqual([name for name, _ in secs], ["entities", "concepts"])

    def test_an_empty_list_is_not_a_section(self):
        """A heading with no rows would otherwise be a named group of nothing, which the
        ratio would have to special-case."""
        body = HEAD + "## Entities\n\n## Concepts\n\n" + bullets(PROPER)
        self.assertEqual([n for n, _ in agent.lookup_list_sections(body)], ["concepts"])


if __name__ == "__main__":
    unittest.main()
