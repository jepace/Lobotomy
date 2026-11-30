"""How many new sections one ingest may add to one page.

**This is what the dated-heading refusal was a proxy for, and the measurement is why it
was replaced.** That rule refused any heading carrying a year. Asked *"Why wouldn't 2026
Midterm Elections be a valid topic, and I know 'Midterm Elections' aren't better. What
problem are we trying to solve with the date stuff and is there a better way?"* — and
counted against the eleven sections that prompted the rule, it catches **three**: one
dated, two with "Recent". The other eight were Leadership, Legal Challenges, Political
Treatment ×2, Election Reporting, Political Advertising Role, State Legislative
Initiatives and Contemporary Political Proposals — all perfectly ordinary names, all
waved through.

So the rule missed the majority of the thing it existed for, *and* refused names that are
correct: "## 2026 Senate Campaign" is how a politician's page is structured, and "Senate
Campaign" cannot hold two campaigns, so the refusal made the pile more likely rather than
less. The defect was never the name. It is the COUNT, so the count is what this measures.

Scoped per page per session on purpose. A page legitimately grows sections over its life,
and two different articles each adding one is exactly how that should happen; what is
wrong is one article turning one page into a changelog of headings.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.w.page("entities/ricketts.md", title="Pete Ricketts", type="entity",
                    body="# Pete Ricketts\n\n## Overview\n\nA senator.\n")
        agent.init_session()
        agent._read_file("wiki/entities/ricketts.md")
        self.p = "wiki/entities/ricketts.md"

    def add(self, section, path=None):
        return agent.TOOL_FNS["append_section"](
            {"path": path or self.p, "section": section, "text": "Something happened."})

    def sections(self, rel="entities/ricketts.md"):
        text = (self.w.wiki / rel).read_text(encoding="utf-8")
        return [n for _lvl, n in agent._page_section_names(text, "")]


class TheBudgetTest(_Base):
    def test_the_first_two_are_allowed(self):
        """Two is an article that genuinely opened a subject the page lacked."""
        for name in ("2026 Senate Campaign", "Legal Challenges"):
            with self.subTest(name=name):
                self.assertFalse(self.add(name).startswith("Error:"))
        self.assertIn("Legal Challenges", self.sections())

    def test_the_second_one_warns(self):
        """A warning that arrives WITH the write is cheap, and the model is about to decide
        where the next paragraph goes — which is when it needs this."""
        self.add("2026 Senate Campaign")
        r = self.add("Legal Challenges")
        self.assertFalse(r.startswith("Error:"), r)
        self.assertIn("One more will be refused", r)

    def test_the_third_is_refused(self):
        self.add("2026 Senate Campaign")
        self.add("Legal Challenges")
        r = self.add("Leadership")
        self.assertTrue(r.startswith("Error:"), r)
        self.assertNotIn("Leadership", self.sections())

    def test_the_refusal_names_moves_that_work(self):
        """Principle 4. It refuses rather than reports precisely BECAUSE it can name
        somewhere for the text to go — the duplicate-name note reports instead, because
        deciding two headings are one subject is a judgement with no escape hatch."""
        self.add("2026 Senate Campaign")
        self.add("Legal Challenges")
        r = self.add("Leadership")
        self.assertIn("update_section", r)
        self.assertIn("add_timeline_entry", r)
        self.assertIn("create_file", r)
        # It names what is already on the page, which is the thing the model lacks.
        self.assertIn("Overview", r)
        self.assertIn("not wasted", r)

    def test_appending_to_an_EXISTING_section_is_never_charged(self):
        """The budget is about creating headings, not about writing."""
        self.add("2026 Senate Campaign")
        self.add("Legal Challenges")
        for _ in range(5):
            r = agent.TOOL_FNS["append_section"](
                {"path": self.p, "section": "Overview", "text": "More prose."})
            self.assertFalse(r.startswith("Error:"), r)

    def test_each_page_has_its_own_budget(self):
        """One article adding a section to each of thirty pages is not this defect."""
        self.add("2026 Senate Campaign")
        self.add("Legal Challenges")
        self.assertTrue(self.add("Leadership").startswith("Error:"))
        self.w.page("entities/osborn.md", title="Dan Osborn", type="entity",
                    body="# Dan Osborn\n\n## Overview\n\nA candidate.\n")
        agent._read_file("wiki/entities/osborn.md")
        r = self.add("Campaign Finance", path="wiki/entities/osborn.md")
        self.assertFalse(r.startswith("Error:"), r)

    def test_a_new_session_starts_fresh(self):
        """A page grows sections over its life; what is wrong is one ARTICLE doing it."""
        self.add("2026 Senate Campaign")
        self.add("Legal Challenges")
        self.assertTrue(self.add("Leadership").startswith("Error:"))
        agent.init_session()
        agent._read_file("wiki/entities/ricketts.md")
        self.assertFalse(self.add("Leadership").startswith("Error:"))

    def test_a_refused_HEADING_does_not_spend_the_budget(self):
        """Counted only once the write lands. Counting at the check would spend the budget
        on a call the heading rules went on to refuse, so a model fixing a heading name
        would find the budget gone for a section it never created."""
        self.add("2026 Senate Campaign")
        self.assertTrue(self.add("Recent Developments").startswith("Error:"))
        # The recency refusal did not consume the second slot.
        r = self.add("Legal Challenges")
        self.assertFalse(r.startswith("Error:"), r)
        self.assertIn("One more will be refused", r)


class ABroadArticleTest(_Base):
    """A broad source legitimately produces a lot of headings, and the budget must not
    touch that. Asked directly: *"if I ingest a wikipedia page on a new topic, one would
    expect a bunch of headers because it is a broad article; does that work?"*

    It does, and the reason is structural rather than a carve-out: the budget lives in
    `append_section`'s new-section branch, and a broad article's headings do not arrive
    one `append_section` at a time. A NEW page is born whole from one `create_file` call,
    and an existing page is restructured with `update_file`. The budget counts
    **headings bolted onto a page that already exists, one per call**, which is the shape
    of a changelog and not the shape of an article.

    Pinned here because the three paths are in different functions, so nothing else says
    out loud that only one of them is charged.
    """

    def test_a_new_page_may_be_born_with_many_sections(self):
        """create_file writes the whole page in one call. Twelve sections is an
        encyclopedia article, not a pile."""
        names = ["Overview", "History", "Etymology", "Geography", "Demographics",
                 "Economy", "Government", "Culture", "Education", "Transport",
                 "Notable People", "See Also"]
        body = "# Tuvalu\n\n" + "".join(f"## {n}\n\nSomething about {n}.\n\n" for n in names)
        r = agent.TOOL_FNS["create_file"](
            {"path": "wiki/entities/tuvalu.md", "title": "Tuvalu", "type": "entity",
             "body": body})
        self.assertFalse(r.startswith("Error:"), r)
        got = self.sections("entities/tuvalu.md")
        for n in names:
            self.assertIn(n, got)

    def test_a_whole_page_rewrite_may_add_many_sections(self):
        """The right move for a broad source landing on a thin existing page. update_file
        needs full read coverage, which setUp has, and is not charged."""
        names = ["Overview", "History", "Positions", "Elections", "Committees",
                 "Business Career", "Personal Life"]
        body = ("# Pete Ricketts\n\n"
                + "".join(f"## {n}\n\nSomething about {n}.\n\n" for n in names))
        r = agent.TOOL_FNS["update_file"]({"path": self.p, "content": body})
        self.assertFalse(r.startswith("Error:"), r)
        got = self.sections()
        for n in names:
            self.assertIn(n, got)

    def test_only_append_section_is_charged(self):
        """The discriminator stated as an assertion: the same seven headings that go
        through `update_file` in one call are refused when bolted on one at a time."""
        self.add("History")
        self.add("Positions")
        self.assertTrue(self.add("Elections").startswith("Error:"))


class WhatItReplacesTest(_Base):
    def test_the_eight_dateless_names_are_what_this_catches(self):
        """The names from the real ingest. The date rule saw none of these."""
        dateless = ["Leadership", "Legal Challenges", "Political Treatment",
                    "Election Reporting", "Political Advertising Role",
                    "State Legislative Initiatives", "Contemporary Political Proposals"]
        refused = 0
        for name in dateless:
            if self.add(name).startswith("Error:"):
                refused += 1
        self.assertEqual(refused, len(dateless) - agent._NEW_SECTIONS_PER_PAGE,
                         "everything past the budget should be refused")

    def test_a_named_event_heading_is_accepted_and_costs_one_slot(self):
        """Both halves of the change in one assertion: the name is legal, and it is still
        counted — the budget is what limits proliferation, not the spelling."""
        r = self.add("2026 Midterm Elections")
        self.assertFalse(r.startswith("Error:"), r)
        self.assertIn("2026 Midterm Elections", self.sections())
        self.add("Legal Challenges")
        self.assertTrue(self.add("Leadership").startswith("Error:"))


if __name__ == "__main__":
    unittest.main()
