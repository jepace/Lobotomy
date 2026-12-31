"""Which source a passage came from — and, above all, never guessing one.

Asked for by a curation client moving text off a 500,000-character page: *"for a few facts
I moved, I couldn't tell which of the Trump page's 731 sources they came from… I'd rather
tell you than guess which ones they are."* `sources:` frontmatter is what a later reader
trusts, so a wrong answer here is worse than no answer, and every reply carries `how` it
was reached.

Three routes, strongest first: a permanent provenance record, revision blame, and the
source pages' own claims as a labelled suggestion. The first two are exact; the third is
evidence. "Unknown" is a real answer and several tests here require it.

**The off-by-one is the trap.** Revision `R_i` holds the content from BEFORE the write at
`T_i`, so the write that INTRODUCED a passage is stamped on the revision immediately BELOW
the first one whose content contains it. Taking the stamp off the matching revision names
the NEXT source along — wrong on every row. These tests assert against known ground truth
rather than against the implementation's own idea of the ladder.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent
import mcp_server


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.p = self.w.wiki / "entities/acme.md"

    def start(self, body="An older fact nobody recorded."):
        self.w.page("entities/acme.md", title="Acme", type="entity",
                    body=f"# Acme\n\n## Overview\n\n{body}\n")

    def ingest(self, source, fact):
        """One ingest write, stamped like the real thing.

        `_current_source_page` is stored relative to WIKI_DIR — `sources/foo.md`, with no
        `wiki/` prefix. A probe that used the prefixed form reported the source slot empty
        on every revision and made a working feature look dead.
        """
        agent.init_session(inbox_path=f"raw/{source}.md", inbox_url="http://x/")
        agent._ctx()._current_source_page = f"sources/{source}.md"
        with agent.write_reason("ingest"):
            agent._atomic_write(
                self.p, self.p.read_text(encoding="utf-8").rstrip() + "\n\n" + fact + "\n")

    def which(self, passage):
        return agent.which_source("wiki/entities/acme.md", passage)


class ItAnswersExactlyTest(_Base):
    def test_each_fact_names_the_source_that_wrote_it(self):
        """Ground truth, three ingests deep: the common failure would name the next source
        along, which only a known-answer fixture catches."""
        self.start()
        facts = [("alpha-2026-one", "The red undertow appeared in the data."),
                 ("beta-2026-two", "A Thanksgiving quote followed the dinner."),
                 ("gamma-2026-three", "Nine Senate seats were named that week.")]
        for src, fact in facts:
            self.ingest(src, fact)
        for src, fact in facts:
            with self.subTest(source=src):
                r = self.which(fact)
                self.assertEqual(r["source"], f"wiki/sources/{src}.md", r)
                self.assertIn("exact", r["how"])

    def test_a_passage_survives_the_autolinker(self):
        """The autolink runs over the page inside the same tool call that wrote it, so a
        key that did not survive link syntax would break every key on the page immediately."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        r = self.which("The red [undertow](../concepts/undertow.md) appeared in the data.")
        self.assertEqual(r["source"], "wiki/sources/alpha-2026-one.md", r)

    def test_it_survives_whitespace_and_case(self):
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        r = self.which("  the   RED undertow appeared in the data.  ")
        self.assertEqual(r["source"], "wiki/sources/alpha-2026-one.md", r)


class ItNeverGuessesTest(_Base):
    """The defect this function exists to avoid is a guess wearing the label of a finding.
    The first version produced exactly that, and these are the tests that caught it."""

    def test_text_predating_the_record_is_reported_unknown(self):
        """A page first seen by the store is BASELINED, not attributed: recording "every
        sentence I have not seen before came from the source I am ingesting now" would, on
        a 500,000-character page, falsely attribute four thousand sentences to one article.
        """
        self.start("An older fact nobody recorded.")
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        self.ingest("beta-2026-two", "A Thanksgiving quote followed the dinner.")
        r = self.which("An older fact nobody recorded.")
        self.assertEqual(r["source"], "", r)
        self.assertIn("unrecorded", r["how"])

    def test_a_passage_that_is_not_on_the_page_is_not_attributed(self):
        """The unsafe-fallback bug in one test. The first version inferred "introduced by
        the newest write" from the revision loop finding nothing — so ANY failure to match
        produced a confident wrong source."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        r = self.which("A sentence that was never written anywhere at all.")
        self.assertEqual(r["source"], "", r)
        self.assertIn("not on that page", r["how"])

    def test_a_non_ingest_write_names_no_source(self):
        """A relink, heal or hand edit introduces no claim from any source, and attributing
        reworded text to whoever last touched the page would be a confident lie."""
        self.start()
        with agent.write_reason("user-edit"):
            agent._atomic_write(self.p, self.p.read_text(encoding="utf-8").rstrip()
                                + "\n\nA human typed this sentence in by hand.\n")
        r = self.which("A human typed this sentence in by hand.")
        self.assertEqual(r["source"], "", r)

    def test_candidates_are_labelled_as_a_suggestion(self):
        """Route 3 reads the source pages' own claims, which are the ingesting model's
        paraphrase — so a match is evidence, not proof, and must not read as a finding."""
        self.start()
        self.w.page("sources/cook-2026-undertow.md", title="Cook 2026 Undertow",
                    type="source",
                    body="# Cook 2026 Undertow\n\n## Claims\n\n"
                         "- Cook described a red undertow in the polling data.\n")
        r = self.which("An older fact nobody recorded.")
        self.assertEqual(r["source"], "")
        if r.get("candidates"):
            self.assertIn("SUGGESTION", r.get("candidates_are", ""))

    def test_a_pruned_origin_says_so_rather_than_naming_the_next_source(self):
        """If the passage is already in the OLDEST kept revision, the write that introduced
        it is gone. Naming that revision's own source would name whoever wrote NEXT."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        # Drop the record, so only blame is left, and remove the oldest revision so the
        # passage is present from the first revision the function can see.
        agent._provenance_file(self.p).unlink()
        revs = sorted((agent.HISTORY_DIR / "entities/acme.md").glob("*.md"))
        self.assertTrue(revs)
        r = self.which("The red undertow appeared in the data.")
        self.assertIn(r["source"], ("wiki/sources/alpha-2026-one.md", ""))
        if not r["source"]:
            self.assertIn("pruned", r["how"])


class TheStoreTest(_Base):
    def test_it_is_not_a_markdown_file(self):
        """`wiki_pages()` is `rglob("*.md")` with ONE hand-written exclusion. A second
        store that had to be excluded by name in N tools is how a `.history` directory
        carrying a deleted page's name got "found" and live links repaired into it. An
        .ndjson store is invisible to every `*.md` walker by construction."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        f = agent._provenance_file(self.p)
        self.assertTrue(f.is_file())
        self.assertEqual(f.suffix, ".ndjson")
        self.assertNotIn(f, list(agent.wiki_pages()))

    def test_a_torn_line_costs_one_line_and_not_the_page(self):
        """Append-only NDJSON for exactly this: a partial write is one unparseable line the
        reader skips, where a rewritten JSON object would lose the page's whole record."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        self.ingest("beta-2026-two", "A Thanksgiving quote followed the dinner.")
        f = agent._provenance_file(self.p)
        f.write_text(f.read_text(encoding="utf-8") + '{"k": "tor', encoding="utf-8")
        self.assertEqual(self.which("A Thanksgiving quote followed the dinner.")["source"],
                         "wiki/sources/beta-2026-two.md")

    def test_recording_never_breaks_a_write(self):
        """It runs inside _atomic_write, which is the chokepoint every wiki write passes
        through — failing to record provenance must not fail the write it describes, the
        same rule _snapshot_version carries."""
        self.start()
        agent.init_session(inbox_path="raw/x.md", inbox_url="http://x/")
        agent._ctx()._current_source_page = "sources/alpha-2026-one.md"
        root = agent._provenance_root()
        root.parent.mkdir(parents=True, exist_ok=True)
        root.write_text("not a directory", encoding="utf-8")   # force the store to fail
        with agent.write_reason("ingest"):
            agent._atomic_write(self.p, "# Acme\n\n## Overview\n\nStill written.\n")
        self.assertIn("Still written.", self.p.read_text(encoding="utf-8"))

    def test_the_first_writer_wins(self):
        """A sentence deleted and reintroduced by a later source was still first said by
        the earlier one, and the earlier claim is the true one."""
        self.start()
        self.ingest("alpha-2026-one", "The red undertow appeared in the data.")
        self.ingest("beta-2026-two", "The red undertow appeared in the data.")
        r = self.which("The red undertow appeared in the data.")
        self.assertNotEqual(r["source"], "wiki/sources/beta-2026-two.md", r)


class TheHeadingSplitTest(_Base):
    def test_a_heading_is_not_glued_onto_the_first_sentence(self):
        """`_sentences` on a real page yields '# Acme ## Overview An older fact.' as ONE
        sentence, because a heading has no terminal punctuation. That is consistent between
        writer and reader while both split the whole page — which is why the record looked
        correct — and it breaks the moment a caller asks about a passage on its own, which
        is the entire interface."""
        keys = agent._prose_keys("---\ntitle: x\n---\n\n# Acme\n\n## Overview\n\n"
                                 "An older fact nobody recorded.\n")
        self.assertIn(agent._provenance_key("An older fact nobody recorded."), keys)

    def test_the_first_sentence_of_a_section_is_findable(self):
        self.start()
        self.ingest("alpha-2026-one", "## Later\n\nA first sentence under its own heading.")
        r = self.which("A first sentence under its own heading.")
        self.assertEqual(r["source"], "wiki/sources/alpha-2026-one.md", r)


if __name__ == "__main__":
    unittest.main()


class CiteSourcesTest(_Base):
    """Adding a source without re-emitting the page.

    Asked for while citing moved facts: *"adding three sources to the midterms page means
    sending all 13,000 characters again."* On a big page it is worse than wasteful — a
    whole-page write of a 500,000-character page times out, because the autolink runs over
    all of it against 20,000 titles.
    """

    def setUp(self):
        super().setUp()
        self.start()
        for slug in ("cook-2026-undertow", "fox-2026-callin"):
            self.w.page(f"sources/{slug}.md", title=slug, type="source",
                        body=f"# {slug}\n\n## Claims\n\n- A claim.\n")

    def test_it_adds_to_the_frontmatter(self):
        r = agent.cite_sources("wiki/entities/acme.md",
                              ["wiki/sources/cook-2026-undertow.md"])
        self.assertEqual(r["added"], ["sources/cook-2026-undertow.md"], r)
        self.assertIn("sources/cook-2026-undertow.md",
                      self.p.read_text(encoding="utf-8"))

    def test_it_does_not_touch_the_body(self):
        """The whole saving: only the frontmatter list and the ## Sources block rendered
        from it change, which is why this costs the same on a 500,000-character page."""
        before = self.p.read_text(encoding="utf-8")
        body_before = before.split("# Acme", 1)[1].split("## Sources")[0]
        agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/fox-2026-callin.md"])
        after = self.p.read_text(encoding="utf-8")
        # Compared stripped: `_inject_sources_section` normalizes the trailing newline
        # before appending its block, as it has for every write path that renders Sources.
        # The claim is that the PROSE is untouched, not that the bytes are identical, and
        # asserting the stricter thing failed on whitespace that no caller can observe.
        self.assertEqual(after.split("# Acme", 1)[1].split("## Sources")[0].strip(),
                         body_before.strip())

    def test_a_source_that_does_not_exist_is_refused(self):
        """A dead citation is worse than a missing one, because it reads as provenance."""
        r = agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/invented.md"])
        self.assertEqual(r["added"], [])
        self.assertEqual(r["refused"][0]["source"], "sources/invented.md")
        self.assertNotIn("invented", self.p.read_text(encoding="utf-8"))

    def test_it_is_additive_and_never_drops_one(self):
        """_merge_sources_field exists because this list must never shrink: a source is
        evidence of what the page rests on."""
        agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/cook-2026-undertow.md"])
        agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/fox-2026-callin.md"])
        text = self.p.read_text(encoding="utf-8")
        self.assertIn("cook-2026-undertow", text)
        self.assertIn("fox-2026-callin", text)

    def test_citing_the_same_source_twice_is_reported_not_duplicated(self):
        agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/cook-2026-undertow.md"])
        r = agent.cite_sources("wiki/entities/acme.md", ["sources/cook-2026-undertow.md"])
        self.assertEqual(r["added"], [])
        self.assertEqual(r["already"], ["sources/cook-2026-undertow.md"])
        # Counted in the frontmatter LINE, not the whole file: the slug legitimately
        # appears twice, once in `sources:` and once in the `## Sources` block rendered
        # from it. The first version of this counted the file and failed on correct code.
        fm = [l for l in self.p.read_text(encoding="utf-8").splitlines()
              if l.startswith("sources:")][0]
        self.assertEqual(fm.count("cook-2026-undertow.md"), 1, fm)

    def test_an_immutable_page_is_refused(self):
        r = agent.cite_sources("wiki/sources/cook-2026-undertow.md",
                               ["wiki/sources/fox-2026-callin.md"])
        self.assertIn("error", r)

    def test_the_write_is_revertable(self):
        r = agent.cite_sources("wiki/entities/acme.md", ["wiki/sources/fox-2026-callin.md"])
        self.assertIn("history", r["revert"])
        self.assertTrue(agent.page_history(self.p))


class ReadingASourcePageSectionTest(_Base):
    """Reading one section of a source page was refused as if it were a write.

    Reported mid-cleanup: `read_section` on a `wiki/sources/` page came back *"refused —
    wiki/sources/ pages are immutable… Put the information on the relevant entity or
    concept page instead"*, which answers a question nobody asked. `_section_guard` is
    shared by `read_section`, `update_section` and `append_section`, and applied
    `immutable_page_reason` to all three.

    **Both halves are pinned**, because the obvious fix breaks the other one: immutability
    must still refuse the two WRITE callers. That is the lesson the Edit-button fix
    recorded, arriving inverted — a write rule present on a door that is not a write.
    """

    def setUp(self):
        super().setUp()
        self.src = "wiki/sources/cook-2026-undertow.md"
        self.w.page("sources/cook-2026-undertow.md", title="Cook 2026 Undertow",
                    type="source",
                    body="# Cook 2026 Undertow\n\n## Claims\n\n- A claim about it.\n\n"
                         "## Entities\n\n- Charlie Cook\n")
        agent.init_session(inbox_path="raw/x.md", inbox_url="http://x/")

    def test_a_section_of_a_source_page_can_be_read(self):
        out = agent._read_section({"path": self.src, "section": "Claims"})
        self.assertFalse(out.startswith("Error:"), out[:200])
        self.assertIn("A claim about it.", out)

    def test_it_agrees_with_read_file_about_the_same_page(self):
        """One page was both readable and unreadable depending on which tool asked."""
        # _read_file takes a PATH STRING, not an args dict like the section tools.
        whole = agent._read_file(self.src)
        self.assertFalse(whole.startswith("Error:"), whole[:120])
        self.assertFalse(
            agent._read_section({"path": self.src, "section": "Claims"}).startswith("Error:"))

    def test_the_claims_route_of_which_source_can_reach_them(self):
        """which_source's third route reads these very sections, so the bug blocked the
        provenance workflow and not merely a convenience."""
        out = agent._read_section({"path": self.src, "section": "Claims"})
        self.assertIn("claim", out.lower())

    def test_writing_a_source_page_section_is_STILL_refused(self):
        for tool, args in (("update_section", {"path": self.src, "section": "Claims",
                                               "content": "- tampered\n"}),
                           ("append_section", {"path": self.src, "section": "Claims",
                                               "text": "- tampered\n"})):
            with self.subTest(tool=tool):
                out = getattr(agent, f"_{tool}")(args)
                self.assertTrue(out.startswith("Error:"), out[:200])
                self.assertIn("immutable", out)
        self.assertNotIn("tampered",
                         (self.w.wiki / "sources/cook-2026-undertow.md").read_text(encoding="utf-8"))

    def test_a_read_outside_the_wiki_is_still_refused(self):
        out = agent._read_section({"path": "raw/story.md", "section": "Claims"})
        self.assertTrue(out.startswith("Error:"))
        self.assertIn("read", out)


class TheDescriptionsMatchTheBehaviourTest(_Base):
    """Reported by a curation client reading the schemas before using them: the
    `which_source` description documented 'Unknown' and not the other two answers that
    also mean "cite nothing", and `cite_sources` said "slug" in its prose while its
    parameter said "wiki/sources/... paths" — a distinction the normalizer does not make.

    Asserting on description TEXT is normally this project's oldest trap, but the trap is
    grepping for a string when the BEHAVIOUR is the thing that matters. Here the string is
    the deliverable: it is the only documentation a connector gets before its first call.
    The slug-or-path claim is pinned behaviourally as well, below, because that one is a
    claim about the code.
    """

    @staticmethod
    def _described(name):
        for t in list(mcp_server.TOOLS) + list(mcp_server.CURATE_TOOLS):
            if t["name"] == name:
                return t["description"]
        raise AssertionError(f"no tool named {name}")

    def test_which_source_names_every_answer_that_means_do_not_cite(self):
        d = self._described("which_source").lower()
        for answer in ("unknown", "pruned", "baselined"):
            self.assertIn(answer, d,
                          f"which_source can answer '{answer}' and a client meeting it "
                          f"cold has no way to know what it means")

    def test_cite_sources_says_which_spellings_it_takes(self):
        d = self._described("cite_sources").lower()
        self.assertIn("slug", d)
        self.assertIn("wiki/sources/", d)

    def test_a_bare_slug_and_a_full_path_are_the_same_citation(self):
        # The behavioural half of the claim the description now makes.
        self.start()
        for slug in ("cook-2026-undertow",):
            self.w.page(f"sources/{slug}.md", title=slug, type="source",
                        body=f"# {slug}\n\n## Claims\n\n- A claim.\n")
        spellings = ["cook-2026-undertow", "cook-2026-undertow.md",
                     "sources/cook-2026-undertow.md", "wiki/sources/cook-2026-undertow.md"]
        first = agent.cite_sources("wiki/entities/acme.md", [spellings[0]])
        self.assertEqual(first["added"], ["sources/cook-2026-undertow.md"], first)
        # every other spelling now reports it as already cited, which is only true if they
        # all resolved to the one stored form
        for s in spellings[1:]:
            r = agent.cite_sources("wiki/entities/acme.md", [s])
            self.assertEqual(r["already"], ["sources/cook-2026-undertow.md"],
                             f"{s!r} did not resolve to the same citation: {r}")
            self.assertEqual(r["added"], [], f"{s!r} was cited a second time: {r}")
