"""A page must never link to its own file.

Reported by an MCP client in the middle of a real cleanup, confirmed on two live pages and
removed by hand on both: *"if the surviving page mentions the old name ('also the Labor
Department'), the merge links that phrase to the page itself with a bare relative path.
When the page is then renamed, that link breaks."*

**The reported cause was the autolinker and it was not**, which is why this module starts
by proving that. Measured before changing anything: `_autolink` already excludes a page's
own title AND its aliases, so a page whose body names itself is left as prose. The
self-link is made by `merge_page`'s repoint loop — the survivor legitimately linked to the
loser, the merge repoints every link that pointed at the loser, and the survivor's own
link is one of them.

**Why two of these sat on a live wiki unnoticed.** `os.path.relpath` to a sibling is a
BARE filename, so the merge wrote `](department-of-labor.md)` — which resolves perfectly
well while the page keeps that name. `/wiki/lint` reports links that do not resolve, so
there was nothing to see until a rename moved the file.

Three fixes, three call sites, one helper:

  * `merge_page` STRIPS the survivor's own link rather than repointing it. Skipping it
    would be worse than either, because the loser is about to be deleted and the link
    would dangle.
  * `rename_page` handles the renamed page's own links, which it never looked at — the
    loop skips `src` deliberately, and "skip it" silently included its links.
  * `heal_pages` repairs the pages already carrying one, because prevention alone freezes
    the damage: the lesson `_MANGLED_URL_RE` and `_unlink_in_code` each paid for, and this
    one is known to exist on disk because it was found there.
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
        agent._title_map_cache = None

    def body_of(self, rel):
        return (self.w.wiki / rel).read_text(encoding="utf-8")

    def line_with(self, rel, needle):
        return next(l for l in self.body_of(rel).splitlines() if needle in l)


class TheAutolinkerIsInnocentTest(_Base):
    """The report named `_autolink` and it was already correct. Kept as a test because the
    next person to read the report will reach for the same suspect, and because if this
    ever regresses every page in the wiki grows a self-link."""

    def test_a_page_naming_itself_in_its_own_body_is_left_as_prose(self):
        self.w.page("entities/labor-department.md", title="Labor Department",
                    type="entity",
                    body="# Labor Department\n\n## Overview\n\nThe Labor Department acts.\n")
        agent._autolink({"path": "wiki/entities/labor-department.md"})
        self.assertNotIn("](", self.line_with("entities/labor-department.md", "acts"))

    def test_its_own_ALIAS_is_left_as_prose_too(self):
        """Which is the shape a merge creates, since a merge adds the loser's title as an
        alias of the survivor."""
        self.w.page("entities/dept-of-labor.md", title="Department of Labor", type="entity",
                    body="# Department of Labor\n\n## Overview\n\nAlso the Labor Dept here.\n")
        p = self.w.wiki / "entities/dept-of-labor.md"
        p.write_text(p.read_text(encoding="utf-8").replace(
            "type: entity", 'type: entity\naliases: ["Labor Dept"]'), encoding="utf-8")
        agent._title_map_cache = None
        agent._autolink({"path": "wiki/entities/dept-of-labor.md"})
        self.assertNotIn("](", self.line_with("entities/dept-of-labor.md", "here"))


class StripSelfLinksTest(_Base):
    def setUp(self):
        super().setUp()
        self.w.page("entities/a.md", title="A", type="entity", body="# A\n\n## Overview\n\nx\n")
        self.p = self.w.wiki / "entities/a.md"

    def test_a_self_link_with_no_fragment_becomes_plain_text(self):
        out, stripped, frag = agent.strip_self_links(
            self.p, "Also [the old name](a.md), which is this page.")
        self.assertEqual(out, "Also the old name, which is this page.")
        self.assertEqual((stripped, frag), (1, 0))

    def test_the_bare_sibling_form_is_recognised(self):
        """`os.path.relpath` to a sibling has no directory part, and that spelling is
        exactly what the merge wrote — and what resolved, which is why lint was quiet."""
        for target in ("a.md", "./a.md", "../entities/a.md"):
            with self.subTest(target=target):
                _out, stripped, _f = agent.strip_self_links(self.p, f"[x]({target})")
                self.assertEqual(stripped, 1)

    def test_a_self_link_WITH_a_fragment_keeps_the_fragment(self):
        """A link to one's own section is real navigation, so stripping it would lose
        something — but a bare fragment is correct AND rename-proof, which repointing the
        path would not be. Fixing it rather than repointing is what stops this returning
        on the next rename."""
        out, stripped, frag = agent.strip_self_links(
            self.p, "See [the timeline](a.md#timeline).")
        self.assertEqual(out, "See [the timeline](#timeline).")
        self.assertEqual((stripped, frag), (0, 1))

    def test_a_link_to_another_page_is_untouched(self):
        self.w.page("entities/b.md", title="B", type="entity", body="# B\n\n## Overview\n\ny\n")
        text = "See [B](b.md) and [B again](../entities/b.md)."
        self.assertEqual(agent.strip_self_links(self.p, text)[0], text)

    def test_external_and_fragment_only_links_are_untouched(self):
        text = "[site](https://example.com) [mail](mailto:a@b.c) [below](#overview)"
        self.assertEqual(agent.strip_self_links(self.p, text)[0], text)

    def test_it_is_idempotent(self):
        """Any pass `heal_pages` runs needs this, or the page gets an identical revision on
        every startup for ever — the drift loop a cosmetic repair turned into once before."""
        once = agent.strip_self_links(self.p, "[x](a.md) and [y](a.md#s)")[0]
        twice, s, f = agent.strip_self_links(self.p, once)
        self.assertEqual(twice, once)
        self.assertEqual((s, f), (0, 0))


class MergeDoesNotCreateSelfLinksTest(_Base):
    def _setup(self):
        self.w.page("entities/department-of-labor.md", title="Department of Labor",
                    type="entity",
                    body=("# Department of Labor\n\n## Overview\n\nIt acts. Also "
                          "[the Labor Department](../entities/labor-department.md), the "
                          "older name.\n"))
        self.w.page("entities/labor-department.md", title="Labor Department", type="entity",
                    body="# Labor Department\n\n## Overview\n\nIt acts.\n")
        agent._title_map_cache = None

    def test_the_survivors_own_link_becomes_plain_text(self):
        self._setup()
        r = agent.merge_page("wiki/entities/labor-department.md",
                             "wiki/entities/department-of-labor.md", dry_run=False)
        self.assertFalse(r.get("error"), r)
        line = self.line_with("entities/department-of-labor.md", "older name")
        self.assertNotIn("](", line)
        self.assertIn("the Labor Department", line, "the display text must survive")

    def test_it_is_reported_as_a_strip_rather_than_a_repoint(self):
        """Counting it as a repoint would be a small lie in the one line a reader checks."""
        self._setup()
        r = agent.merge_page("wiki/entities/labor-department.md",
                             "wiki/entities/department-of-labor.md", dry_run=False)
        self.assertEqual(r.get("self_links_stripped"), 1)

    def test_another_page_pointing_at_the_loser_is_still_REPOINTED(self):
        """The fix must not turn every repoint into a strip — that is the tool's whole job."""
        self._setup()
        self.w.page("entities/osha.md", title="OSHA", type="entity",
                    body=("# OSHA\n\n## Overview\n\nPart of "
                          "[the Labor Department](../entities/labor-department.md).\n"))
        agent._title_map_cache = None
        agent.merge_page("wiki/entities/labor-department.md",
                         "wiki/entities/department-of-labor.md", dry_run=False)
        line = self.line_with("entities/osha.md", "Part of")
        self.assertIn("](", line, "a third page's link must be repointed, not stripped")
        target = (self.w.wiki / "entities" /
                  line.split("](", 1)[1].rstrip(").\n")).resolve()
        self.assertEqual(target, (self.w.wiki / "entities/department-of-labor.md").resolve())

    def test_the_link_never_dangles(self):
        """Skipping the survivor's link instead of stripping it would leave it pointing at
        a page the merge is about to delete."""
        self._setup()
        agent.merge_page("wiki/entities/labor-department.md",
                         "wiki/entities/department-of-labor.md", dry_run=False)
        self.assertFalse((self.w.wiki / "entities/labor-department.md").exists())
        body = self.body_of("entities/department-of-labor.md")
        self.assertNotIn("labor-department.md", body)


class RenameHandlesThePagesOwnLinksTest(_Base):
    def _page_with_self_link(self):
        self.w.page("entities/department-of-labor.md", title="Department of Labor",
                    type="entity",
                    body=("# Department of Labor\n\n## Overview\n\nIt acts. Also "
                          "[the Labor Department](department-of-labor.md), the older "
                          "name.\nSee [the timeline](department-of-labor.md#timeline).\n"))
        agent._title_map_cache = None

    def test_a_self_link_does_not_survive_the_rename_pointing_at_a_gone_file(self):
        """The reported breakage. `repointed: 0` was the symptom and it reads as "nothing
        to do"."""
        self._page_with_self_link()
        r = agent.rename_page("wiki/entities/department-of-labor.md",
                              "wiki/entities/us-department-of-labor.md",
                              new_title="U.S. Department of Labor", dry_run=False)
        self.assertFalse(r.get("error"), r)
        body = self.body_of("entities/us-department-of-labor.md")
        self.assertNotIn("](department-of-labor.md)", body)
        self.assertIn("the Labor Department", body)

    def test_the_fragment_half_becomes_a_bare_fragment_and_still_works(self):
        self._page_with_self_link()
        agent.rename_page("wiki/entities/department-of-labor.md",
                          "wiki/entities/us-department-of-labor.md",
                          new_title="U.S. Department of Labor", dry_run=False)
        self.assertIn("[the timeline](#timeline)",
                      self.body_of("entities/us-department-of-labor.md"))

    def test_it_is_reported_rather_than_done_silently(self):
        """A rename that quietly edits the page's prose should say so."""
        self._page_with_self_link()
        r = agent.rename_page("wiki/entities/department-of-labor.md",
                              "wiki/entities/us-department-of-labor.md",
                              new_title="U.S. Department of Labor", dry_run=False)
        self.assertEqual(r.get("self_links_stripped"), 1)
        self.assertEqual(r.get("self_links_refragmented"), 1)
        self.assertTrue(any("linked to itself" in n for n in r.get("notes", [])), r)

    def test_a_dry_run_writes_nothing(self):
        self._page_with_self_link()
        before = self.body_of("entities/department-of-labor.md")
        agent.rename_page("wiki/entities/department-of-labor.md",
                          "wiki/entities/us-department-of-labor.md",
                          new_title="U.S. Department of Labor", dry_run=True)
        self.assertEqual(self.body_of("entities/department-of-labor.md"), before)

    def test_the_pages_links_to_OTHER_pages_still_work_after_the_move(self):
        """Same depth across the four subdirectories, so a sibling-relative link survives.
        Asserted rather than assumed, because a move that changed depth would break all of
        them silently."""
        self.w.page("entities/osha.md", title="OSHA", type="entity",
                    body="# OSHA\n\n## Overview\n\nz\n")
        self.w.page("entities/department-of-labor.md", title="Department of Labor",
                    type="entity",
                    body=("# Department of Labor\n\n## Overview\n\nRuns "
                          "[OSHA](../entities/osha.md).\n"))
        agent._title_map_cache = None
        agent.rename_page("wiki/entities/department-of-labor.md",
                          "wiki/concepts/labor-policy.md", new_title="Labor Policy",
                          dry_run=False)
        moved = self.w.wiki / "concepts/labor-policy.md"
        line = next(l for l in moved.read_text(encoding="utf-8").splitlines()
                    if "Runs" in l)
        target = (moved.parent / line.split("](", 1)[1].rstrip(").\n")).resolve()
        self.assertTrue(target.is_file(), f"{line} broke on the move")


class HealRepairsThePagesAlreadyOnDiskTest(_Base):
    """Prevention alone freezes the damage — and this one is known to be on disk, because
    it was found there by hand on two pages."""

    def test_heal_strips_an_existing_self_link(self):
        self.w.page("entities/education.md", title="Education Department", type="entity",
                    body=("# Education Department\n\n## Overview\n\nFormerly "
                          "[the Education Dept](education.md), renamed.\n"))
        agent._title_map_cache = None
        r = agent.heal_pages()
        self.assertEqual(r.get("self_links_fixed"), 1)
        self.assertNotIn("](education.md)", self.body_of("entities/education.md"))
        self.assertIn("the Education Dept", self.body_of("entities/education.md"))

    def test_heal_is_idempotent_on_it(self):
        """A second pass must write nothing, or the page gets a revision on every startup
        for ever: the drift loop the \\uXXXX repair turned into once before."""
        self.w.page("entities/education.md", title="Education Department", type="entity",
                    body=("# Education Department\n\n## Overview\n\nFormerly "
                          "[the Education Dept](education.md), renamed.\n"))
        agent._title_map_cache = None
        agent.heal_pages()
        after_first = self.body_of("entities/education.md")
        r2 = agent.heal_pages()
        self.assertFalse(r2.get("self_links_fixed"))
        self.assertEqual(self.body_of("entities/education.md"), after_first)

    def test_heal_leaves_a_normal_cross_page_link_alone(self):
        self.w.page("entities/a.md", title="A", type="entity", body="# A\n\n## Overview\n\nx\n")
        self.w.page("entities/b.md", title="B", type="entity",
                    body="# B\n\n## Overview\n\nSee [A](../entities/a.md).\n")
        agent._title_map_cache = None
        agent.heal_pages()
        self.assertIn("](../entities/a.md)", self.body_of("entities/b.md"))


if __name__ == "__main__":
    unittest.main()
