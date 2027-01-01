"""The per-line token gate skips only lines the regex could not have matched.

**Why this gate exists.** Reported as a 90-second save on the live wiki:

    autolink: linked 7 title(s) in wiki/entities/us-department-of-justice.md
              (89.9s, 19960 titles checked)
    POST /api/wiki/.../save -> 200 in 90051ms  << SLOW

Ninety seconds to add seven links. The body prefilter stops helping exactly when it
matters: a wiki about ONE subject draws its ~20,000 titles from one vocabulary, so a page
about the Justice Department shares "department", "justice", "united", "states" with
thousands of them. Measured on a 20,000-title single-domain fixture, **17,696 titles (88%)
survived the body prefilter**, and the longest-token probe then admitted 2,194,141 of
5,308,800 (title, line) pairs — a `combined.sub` over the line for 41% of every pair on
the page, almost none of which can match.

**The first benchmark said 0.25s and was wrong**, which is the fourth time this project
has recorded that. Its synthetic titles each ended in a unique number ("John Smith 1234"),
so the body prefilter rejected 20,000 of 20,000 and the hot loop never ran. What drives
the cost is not the title count, it is **how many titles survive the prefilter** — so a
fixture whose titles and prose do not share a vocabulary measures nothing.

**The safety argument is one sentence: a title match cannot span a line break.** So "every
\\w+ token of the title appears in THIS line" is a valid necessary condition for the title
to match on it — the identical argument the body prefilter already rests on, applied per
line instead of per page. That is what this module checks, and it checks it the only way
that means anything: against the REAL compiled regex, for every pair the gate rejects.

Note what is deliberately NOT done here. Inverting the loop to iterate lines-outer and
look titles up by token would be the textbook fix and it would CHANGE THE OUTPUT: the
once-per-section record is shared across titles, so processing title A over all lines
before title B is what decides which of two names for one page takes a section's single
mention. CLAUDE.md records that the sorted title map is load-bearing for output and not
merely for convergence. This keeps the loop order exactly as it was and only makes the
per-line rejection cheaper, which is why it is a performance change rather than a
behavioural one.
"""
import random
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent

# A single-domain vocabulary: this is the shape that defeats the body prefilter, and
# therefore the only shape in which this gate can be measured or falsified.
PEOPLE_F = ["Donald", "Joseph", "Pam", "Merrick", "Kash", "James", "Robert", "Lisa",
            "John", "Mary", "William", "Elizabeth", "Michael", "Sarah", "Péter"]
PEOPLE_L = ["Trump", "Biden", "Bondi", "Garland", "Patel", "Comey", "Mueller", "Monaco",
            "Smith", "Jones", "Johnson", "Williams", "Magyar", "O'Brien"]
ORGS = ["Department", "Agency", "Commission", "Bureau", "Office", "Council", "Committee",
        "Administration", "Service", "Division", "Task Force", "Board"]
OFS = ["Justice", "Labor", "Energy", "Health", "Education", "Defense", "State",
       "Treasury", "Homeland Security", "Interior", "Commerce"]
PLACES = ["United States", "California", "Texas", "New York", "Florida", "Washington",
          "Virginia", "Georgia", "Arizona", "Michigan"]
CONCEPTS = ["Investigation", "Prosecution", "Indictment", "Subpoena", "Immunity",
            "Pardon", "Oversight", "Reform", "Policy", "Enforcement", "Civil Rights"]
FILLER = ["the", "of", "and", "in", "a", "to", "said", "after", "under", "which", "was",
          "has", "for", "report", "official", "federal", "court", "filed", "announced"]
PROSE = PEOPLE_F + PEOPLE_L + ORGS + OFS + PLACES + CONCEPTS + FILLER


def _mk_title(i, rnd):
    r = i % 7
    if r == 0:
        return f"{rnd.choice(PEOPLE_F)} {rnd.choice(PEOPLE_L)}"
    if r == 1:
        return f"U.S. {rnd.choice(ORGS)} of {rnd.choice(OFS)}"
    if r == 2:
        return f"{rnd.choice(PLACES)} {rnd.choice(ORGS)} of {rnd.choice(OFS)}"
    if r == 3:
        return rnd.choice(CONCEPTS)
    if r == 4:
        return f"{rnd.choice(PLACES)} {rnd.choice(CONCEPTS)}"
    if r == 5:
        return f"{rnd.choice(ORGS)}, {rnd.choice(PLACES)}"
    return f"{rnd.choice(PEOPLE_L)} {rnd.choice(CONCEPTS)}"


def _corpus(w, rnd, n_titles=400, n_lines=60):
    """A wiki of overlapping titles plus one target page drawn from the same words."""
    titles, seen = [], set()
    i = 0
    while len(titles) < n_titles:
        t = _mk_title(i, rnd)
        i += 1
        if t.lower() in seen:
            continue
        seen.add(t.lower())
        titles.append(t)
        d = "entities" if len(titles) % 2 else "concepts"
        w.page(f"{d}/pg{len(titles)}.md", title=t,
               type="entity" if len(titles) % 2 else "concept",
               body=f"# t\n\n## Overview\n\n{' '.join(rnd.choices(PROSE, k=20))}\n")
    paras = []
    for k in range(n_lines):
        s = " ".join(rnd.choices(PROSE, k=40))
        if k % 5 == 0:                       # some lines carry a title verbatim
            s += " " + rnd.choice(titles) + " said so"
        if k % 11 == 0:                      # and some carry an existing link
            s += f" see [a page](../entities/pg1.md) for more"
        paras.append(s.capitalize() + ".")
    body = ("# Target\n\n## Overview\n\n" + "\n\n".join(paras[:n_lines // 2])
            + "\n\n## Detail\n\n" + "\n\n".join(paras[n_lines // 2:]))
    w.page("entities/target.md", title="U.S. Department of Justice", type="entity",
           body=body)
    return titles


class TheGateIsANecessaryConditionTest(unittest.TestCase):
    """Every pair the gate rejects is one the real regex would have left alone.

    This is the oracle, and it uses the PRODUCTION regex rather than a transcription of
    it: it calls `agent._build_title_regex`, the same function `_autolink` compiles
    through. A test that rebuilt the pattern itself would pass while the real one drifted
    away from it.

    It used to read `_title_regex_cache` instead, which worked while every candidate
    title was compiled up front. Compilation is lazy now — a title is compiled on the
    first line it could appear on — so the cache is empty for precisely the titles whose
    lines the gate rejects, which is what this test is about.
    """

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.rnd = random.Random(1234)
        self.titles = _corpus(self.w, self.rnd)
        self.p = self.w.wiki / "entities/target.md"
        agent._autolink_now(self.p)          # fills _title_regex_cache / _title_tokens_cache

    def test_the_fixture_actually_defeats_the_body_prefilter(self):
        """Without this the whole module measures nothing — the trap the first benchmark
        fell into. If the vocabulary stops overlapping, every assertion below passes
        trivially over an empty candidate set."""
        text = self.p.read_text(encoding="utf-8")
        body_tokens = set(re.findall(r"\w+", agent._fold_diacritics(text).lower()))
        survivors = [
            t for t in self.titles
            if (toks := frozenset(re.findall(
                r"\w+", agent._fold_diacritics(t).lower()))) and toks <= body_tokens
        ]
        self.assertGreater(
            len(survivors), len(self.titles) // 4,
            f"only {len(survivors)}/{len(self.titles)} titles survive the body "
            f"prefilter — the fixture's vocabulary no longer overlaps the page, so this "
            f"module is not exercising the gate it exists to check")

    def test_a_rejected_line_could_not_have_matched(self):
        """The safety argument, checked exhaustively over the corpus.

        For every (title, line) the OLD gate admitted and the NEW gate rejects, run the
        real compiled regex and require the substitution to be a no-op. One counterexample
        is a link this change would silently stop creating.
        """
        text = self.p.read_text(encoding="utf-8")
        fm = re.match(r"^(---\s*\n.*?\n---\s*\n)", text, re.DOTALL)
        body = text[len(fm.group(1)):] if fm else text
        lines = body.split("\n")
        lowered = [agent._fold_diacritics(ln).lower() for ln in lines]
        toks = [frozenset(re.findall(r"\w+", s)) for s in lowered]

        checked = skipped = 0
        for title in self.titles:
            needed = agent._title_tokens_cache.get(title)
            if not needed:
                continue                      # never a candidate for this page
            # Built through the production builder rather than read out of the cache.
            # `_autolink` compiles LAZILY — only on a line the title could appear on — so
            # the cache holds nothing for exactly the titles this test is about, and
            # reading it would skip every pair and leave `skipped` at 0.
            combined = agent._build_title_regex(title)
            probe = max(needed, key=len)
            for i, line in enumerate(lines):
                if not line or probe not in lowered[i]:
                    continue                  # the old gate rejected it too
                if needed <= toks[i]:
                    continue                  # the new gate admits it; nothing claimed
                skipped += 1
                # The claim: nothing here for this title to do.
                out = combined.sub(lambda m: m.group(0), line)
                self.assertEqual(
                    out, line,
                    f"the per-line token gate would skip a line the regex can act on:\n"
                    f"  title: {title!r}\n  line:  {line!r}")
                self.assertIsNone(
                    self._title_hit(combined, line),
                    f"the per-line token gate would skip a MATCH:\n"
                    f"  title: {title!r}\n  line:  {line!r}")
                checked += 1
        self.assertGreater(
            skipped, 0,
            "the gate skipped nothing on this corpus, so the assertion above never ran "
            "— the fixture has stopped reaching the code")

    @staticmethod
    def _title_hit(combined, line):
        """The first match whose TITLE group fired, which is the only group that links."""
        for m in combined.finditer(line):
            if m.group(2):
                return m.group(2)
        return None


class ItStillLinksTest(unittest.TestCase):
    """The gate must not be so clever that the autolinker stops working."""

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)

    def test_a_plain_mention_is_still_linked(self):
        self.w.page("entities/doj.md", title="Department of Justice", type="entity",
                    body="# Department of Justice\n\n## Overview\n\nThe DOJ.\n")
        self.w.page("entities/host.md", title="Host", type="entity",
                    body="# Host\n\n## Overview\n\nThe Department of Justice said so.\n")
        p = self.w.wiki / "entities/host.md"
        agent._autolink_now(p)
        self.assertIn("](../entities/doj.md)", p.read_text(encoding="utf-8"))

    def test_an_accented_title_is_still_linked_through_the_gate(self):
        """`lines_tokens` is built from the FOLDED line, like `lines_lower` and
        `body_tokens`. Built from the raw line instead, a title probing for `peter`
        would be rejected by the gate on a line spelling the name `Péter` — the exact
        trap CLAUDE.md records for the `noah's` probe and again for diacritics, and it
        would fail silently as a missing link rather than as an error."""
        self.w.page("entities/pm.md", title="Péter Magyar", type="entity",
                    body="# Péter Magyar\n\n## Overview\n\nA politician.\n")
        self.w.page("entities/host.md", title="Host", type="entity",
                    body="# Host\n\n## Overview\n\nPeter Magyar spoke on Tuesday.\n")
        p = self.w.wiki / "entities/host.md"
        agent._autolink_now(p)
        self.assertIn("](../entities/pm.md)", p.read_text(encoding="utf-8"))

    def test_a_comma_in_the_title_is_still_optional_in_the_text(self):
        """`_FLEX_CHARS[","]` lets a title's comma be absent from prose. The gate uses
        \\w+ tokens, which carry no punctuation, so it cannot interfere — asserted rather
        than assumed, because a gate built on whitespace-words would break this."""
        self.w.page("entities/ucm.md", title="University of California, Merced",
                    type="entity",
                    body="# University of California, Merced\n\n## Overview\n\nA campus.\n")
        self.w.page("entities/host.md", title="Host", type="entity",
                    body="# Host\n\n## Overview\n\nHe attends University of California "
                         "Merced this year.\n")
        p = self.w.wiki / "entities/host.md"
        agent._autolink_now(p)
        self.assertIn("](../entities/ucm.md)", p.read_text(encoding="utf-8"))

    def test_a_link_written_on_a_line_keeps_the_gate_in_step(self):
        """`lines_tokens[i]` is updated at both substitution sites, like `lines_lower[i]`.

        Miss one and a later title is gated against the line as it was BEFORE an earlier
        title linked it — which matters because a substitution removes link syntax as well
        as adding it, so the token set genuinely changes. The failure would be a missing
        link on exactly the lines that already got one, which is the quietest possible
        shape.
        """
        self.w.page("entities/doj.md", title="Department of Justice", type="entity",
                    body="# Department of Justice\n\n## Overview\n\nThe DOJ.\n")
        self.w.page("entities/fbi.md", title="Federal Bureau of Investigation",
                    type="entity",
                    body="# Federal Bureau of Investigation\n\n## Overview\n\nThe FBI.\n")
        self.w.page("entities/host.md", title="Host", type="entity",
                    body="# Host\n\n## Overview\n\n- The Department of Justice oversees "
                         "the Federal Bureau of Investigation closely.\n")
        p = self.w.wiki / "entities/host.md"
        agent._autolink_now(p)
        out = p.read_text(encoding="utf-8")
        self.assertIn("](../entities/doj.md)", out)
        self.assertIn("](../entities/fbi.md)", out)


if __name__ == "__main__":
    unittest.main()
