"""A section cannot grow past the point where any tool can consolidate it.

The guards bounded how many sections a page gains (`_new_section_budget`) and how a
summary grows (`_accreted_dated_sentences`), and **nothing bounded how big one ordinary
section gets**. Measured on a live `donald-trump.md`: 500,000 characters, with "Key
Policies & Actions (2026)" at 148,000 and "Second Presidential Term" at 94,000 — 73% of the
page in two sections, each a pile of bolded one-paragraph news items. No guard fired,
because every individual write was a small, legal addition to a section that permits
additions.

**The cap is the RATCHET condition stated as a precondition.** Past the rewrite budget
`update_section` refuses the shrink, `allow_shrink` needs the section re-emitted whole and
it exceeds the output budget, `update_file` is steered to the section tools far below that
size — and `append_section` still works. So past a certain size the guards make growth the
only legal operation, and `page_report.py` already reports that such a section cannot be
repaired by the agent at any cost. The invariant is the one that keeps the repair
reachable: a section must stay rewritable by the tools that maintain it.

**`update_section` is deliberately NOT capped**, and that asymmetry is the design: a write
that lands over the cap by the update path is usually the repair rather than the damage.
Refusing a consolidation from 148,000 characters down to 40,000 would block the fix and
leave the pile.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


def _prose(n: int) -> str:
    """n-ish characters of sentence-shaped prose.

    Sentence-SHAPED matters: a body of bare words would trip the truncation and
    mid-thought reasoning elsewhere, and `_accreted_dated_sentences` must not fire, so
    nothing here opens with a date.
    """
    one = ("The committee considered the proposal at some length and recorded its view "
           "in the minutes. ")
    return (one * (n // len(one) + 1))[:n]


class _Base(unittest.TestCase):
    #: Half the output budget, which is what _section_rewritable asks.
    def cap(self):
        return agent.output_budget_chars() // 2

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        agent.init_session(inbox_path="raw/x.md", inbox_url="http://example.com/x")

    def page(self, section_chars, section="Key Policies", extra=""):
        body = (f"# Acme\n\n## Overview\n\nAcme is a company.\n\n"
                f"## {section}\n\n{_prose(section_chars)}\n{extra}")
        self.w.page("entities/acme.md", title="Acme", type="entity", body=body)
        return self.w.wiki / "entities/acme.md"

    def append(self, section="Key Policies", text="A further development occurred."):
        return agent._append_section({"path": "wiki/entities/acme.md",
                                      "section": section, "text": text})


class TheCapTest(_Base):
    def test_an_append_that_would_pass_the_budget_is_refused(self):
        self.page(self.cap() + 5_000)
        out = self.append()
        self.assertTrue(out.startswith("Error:"), out[:200])
        self.assertIn("consolidate", out)

    def test_an_ordinary_section_still_takes_an_append(self):
        """The guard must not cry wolf: almost every section in a healthy wiki is far
        under this, and a refusal costs a full round at max_rpm: 1."""
        p = self.page(2_000)
        out = self.append()
        self.assertFalse(out.startswith("Error:"), out[:300])
        self.assertIn("A further development occurred.", p.read_text(encoding="utf-8"))

    def test_a_section_just_under_the_cap_still_takes_a_small_append(self):
        p = self.page(self.cap() - 4_000)
        out = self.append()
        self.assertFalse(out.startswith("Error:"), out[:300])
        self.assertIn("A further development occurred.", p.read_text(encoding="utf-8"))

    def test_the_refused_append_does_not_reach_disk(self):
        p = self.page(self.cap() + 5_000)
        before = p.read_text(encoding="utf-8")
        self.append()
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_links_are_discounted(self):
        """The page is autolinked and the agent writes plain prose, so measuring raw bytes
        would refuse a section whose text is well under the budget. `_unlinked_len` is the
        comparison every other size guard here uses."""
        # Only the link SYNTAX is discounted — a link's display text is real prose and
        # counts. So the fixture needs short display text and long URLs, or it exceeds the
        # cap on unlinked length too and proves nothing. The first version of this test
        # did exactly that.
        linked = "[Acme](../entities/a-rather-long-page-name-for-padding-here.md) " * 300
        p = self.page(self.cap() - 10_000, extra=linked)
        raw = len(p.read_text(encoding="utf-8"))
        self.assertGreater(raw, self.cap(), "fixture does not exceed the cap on raw bytes")
        self.assertFalse(self.append().startswith("Error:"),
                         "links were counted against the budget")


class TheRefusalNamesAMoveTest(_Base):
    """Principle 4: a refusal has to name a call that works. The documented worst case is
    steering the model into another guard, and the worst case HERE would be a refusal with
    no legal move at all — the section cannot be rewritten either."""

    def test_it_names_a_page_of_its_own(self):
        self.page(self.cap() + 5_000)
        self.assertIn("create_file", self.append())

    def test_it_names_the_timeline_when_the_page_has_one(self):
        """`add_timeline_entry` is the one tool not bounded by the output budget — it
        re-renders the section in Python — so it keeps working at any size, which is why
        it is named first."""
        self.page(self.cap() + 5_000,
                  extra="\n## Timeline\n\n- **2026-01-01** — Acme was founded.\n")
        out = self.append()
        self.assertIn("add_timeline_entry", out)
        self.assertLess(out.index("add_timeline_entry"), out.index("create_file"),
                        "the move that works at any size should be named first")

    def test_it_does_not_invent_a_timeline_that_is_not_there(self):
        self.page(self.cap() + 5_000)
        self.assertNotIn("add_timeline_entry", self.append())

    def test_it_names_the_pages_other_sections(self):
        self.page(self.cap() + 5_000)
        self.assertIn("Overview", self.append())

    def test_it_says_not_to_retry(self):
        """A model reading a refusal as 'that did not go through' resends the same call —
        observed three times for one sentence on the summary guard, at ~60s a round."""
        self.assertIn("retry", self.append_to_big().lower())

    def append_to_big(self):
        self.page(self.cap() + 5_000)
        return self.append()

    def test_the_create_file_move_it_names_actually_succeeds(self):
        """Where a refusal names a call, follow its instructions and assert they work —
        the only version of this assertion that proves anything."""
        self.page(self.cap() + 5_000)
        self.assertIn("create_file", self.append())
        self.w.page("sources/acme-2026-report.md", title="Acme 2026 Report", type="source",
                    body="# Acme 2026 Report\n\n## Entities\n\n- Acme\n")
        # `_current_source_page`, with the underscore: the first version of this set
        # `current_source_page`, which created an unused attribute and left the
        # guard seeing nothing — a fixture that cannot reach the code it names.
        agent._ctx()._current_source_page = "wiki/sources/acme-2026-report.md"
        out = agent._create_file({
            "path": "wiki/entities/acme-policy-dispute.md",
            "title": "Acme Policy Dispute", "type": "entity",
            "body": "## Overview\n\nA dispute about policy.\n"})
        self.assertFalse(out.startswith("Error:"), out[:400])


class TheBudgetIsTheCallersTest(_Base):
    def test_a_larger_declared_budget_moves_the_cap(self):
        """The threshold is `_section_rewritable`, which reads the CALLER's budget — the
        same rule three other places ask, rather than a fourth constant to drift."""
        self.page(40_000)
        with agent.output_budget(16_384):
            self.assertTrue(self.append().startswith("Error:"))
        with agent.output_budget(64_000):
            self.assertFalse(self.append().startswith("Error:"))


class TheOtherPathsAreUnchangedTest(_Base):
    def test_update_section_can_still_write_over_the_cap(self):
        """**Deliberate.** A write that lands over the cap by the update path is usually
        the REPAIR: consolidating 148,000 characters to 40,000 is exactly the move this
        exists to make possible, and refusing it would block the fix. That path is also
        self-limiting in a way appending is not — it re-emits the whole section, so it is
        bounded by the output budget at roughly twice this cap."""
        p = self.page(self.cap() + 20_000)
        out = agent._read_section({"path": "wiki/entities/acme.md",
                                   "section": "Key Policies"})
        self.assertNotIn("Error:", out[:40])
        out = agent._update_section({"path": "wiki/entities/acme.md",
                                     "section": "Key Policies",
                                     "content": _prose(self.cap() + 2_000),
                                     "allow_shrink": True})
        self.assertFalse(out.startswith("Error:"), out[:400])
        self.assertIn("committee", p.read_text(encoding="utf-8"))

    def test_a_new_section_is_not_charged_this_cap(self):
        """The cap lives in the existing-section branch. A brand-new section is empty, so
        it could never trip it — asserted so the two branches cannot be confused."""
        self.page(self.cap() + 5_000)
        out = self.append(section="Litigation", text="Acme was sued in 2026.")
        self.assertFalse(out.startswith("Error:"), out[:300])

    def test_the_summary_rule_wins_where_both_apply(self):
        """`_bad_headings`' precedence, for its reason: the accretion refusal is the more
        specific finding and explains something this one cannot."""
        self.page(self.cap() + 5_000, section="Overview")
        out = agent._append_section({"path": "wiki/entities/acme.md",
                                     "section": "Overview",
                                     "text": "In October 2026, Acme opened a plant."})
        self.assertTrue(out.startswith("Error:"))
        self.assertIn("summary", out.lower())


class TheSchemaSaysSoTest(unittest.TestCase):
    def test_lobotomy_md_states_the_rule(self):
        """A guard added in code needs a matching line in LOBOTOMY.md — discovering a rule
        by refusal costs a round; reading it in the schema costs nothing."""
        text = (Path(__file__).resolve().parent.parent / "LOBOTOMY.md").read_text(
            encoding="utf-8")
        self.assertIn("append_section", text)
        self.assertRegex(text, r"outgrown|consolidat")


if __name__ == "__main__":
    unittest.main()
