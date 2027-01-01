"""The repoint prefilter in merge_page and rename_page must change cost, never results.

Both tools repoint every inbound link across the whole wiki. They used to read every page
and then run `_MD_LINK_RE.sub` over all of it with a callback doing two filesystem
resolves PER LINK. Measured on a 3,002-page fixture carrying 75,020 links: 162,056
realpath() calls and 2.61s to repoint 20 pages — 0.67% of the wiki. That is the merge
timeout reported from a live cleanup, and it is a dry run; a real merge adds a history
snapshot per repointed page on top.

The prefilter is the `basename not in text` test the autolinker's group 1 already carries.
It is SOUND because a link can only resolve to the target if its final path component is
the target's filename — `.resolve()` of `a/b/../c.md` still ends in `c.md` — so a page
whose text does not contain that name cannot link to it.

Its PRESENCE cannot be mutation-tested, for `test_autolink_lazy_compile`'s reason:
removing it makes these tools slower and not wrong, so no test can catch its removal.
What is testable is its CORRECTNESS, and being wrong here is expensive in a way the
autolinker's prefilters are not — a page wrongly skipped keeps a link to a DELETED page.
So these are oracle tests: the prefiltered run must produce what an unfiltered run does.

The saving is asserted by COUNTING syscalls, never by timing, for test_inbox_listing's
reason: complexity is what regressed and wall-clock is flaky on someone else's disk.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agent
from harness import TempWiki


def _page(title, body=""):
    return (f'---\ntitle: "{title}"\ntype: entity\n---\n\n'
            f'# {title}\n\n## Overview\n\n{body}\n')


class RepointPrefilterTest(unittest.TestCase):
    """A wiki where most pages cannot link to the target and a few do."""

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.ent = agent.WIKI_DIR / "entities"
        self.ent.mkdir(parents=True, exist_ok=True)
        (self.ent / "loser-page.md").write_text(_page("Loser Page", "Body."),
                                                encoding="utf-8")
        (self.ent / "survivor-page.md").write_text(_page("Survivor Page", "Body."),
                                                   encoding="utf-8")
        # Pages that DO link to the loser, in the three relative shapes that occur.
        self.linkers = []
        for i, target in enumerate(("../entities/loser-page.md",
                                    "loser-page.md",
                                    "../entities/../entities/loser-page.md")):
            nm = f"linker-{i}.md"
            (self.ent / nm).write_text(
                _page(f"Linker {i}", f"See [Loser Page]({target}) for detail."),
                encoding="utf-8")
            self.linkers.append(nm)
        # Decoys: plenty of links, none of them to the loser.
        for i in range(40):
            body = " ".join(
                f"Text [Survivor Page](../entities/survivor-page.md) more words."
                for _ in range(10))
            (self.ent / f"decoy-{i:03d}.md").write_text(
                _page(f"Decoy {i}", body), encoding="utf-8")

    def _snapshot(self):
        return {p.name: p.read_text(encoding="utf-8")
                for p in sorted(self.ent.glob("*.md"))}

    def test_the_fixture_has_pages_the_prefilter_must_not_skip(self):
        """Without this, every other assertion here could pass over an empty set."""
        body = (self.ent / self.linkers[0]).read_text(encoding="utf-8")
        self.assertIn("loser-page.md", body)
        self.assertEqual(len(self.linkers), 3)

    def test_merge_repoints_every_inbound_link_including_dot_dot_paths(self):
        res = agent.merge_page("entities/loser-page.md", "entities/survivor-page.md",
                               dry_run=True)
        repointed = set(res.get("repointed", []))
        for nm in self.linkers:
            self.assertIn(f"entities/{nm}", repointed,
                          f"{nm} links to the loser and was skipped — the prefilter "
                          f"dropped a page whose link would have been left dangling")

    def test_merge_leaves_the_decoys_alone(self):
        res = agent.merge_page("entities/loser-page.md", "entities/survivor-page.md",
                               dry_run=True)
        for rel in res.get("repointed", []):
            self.assertNotIn("decoy-", rel)

    def test_the_prefilter_is_an_oracle_match_for_the_unfiltered_scan(self):
        """Reproduce the ORIGINAL behaviour and require identical results.

        'Unfiltered' is reproduced the way the old loop worked: every page is a
        candidate, so `read_text` is made to return text the prefilter always admits
        while the regex still sees the real body. Comparing the two runs is the only
        assertion that catches a prefilter which is subtly too aggressive.
        """
        filtered = agent.merge_page("entities/loser-page.md",
                                    "entities/survivor-page.md", dry_run=True)

        real_read = Path.read_text
        name = "loser-page.md"

        def always_admit(self_p, *a, **k):
            text = real_read(self_p, *a, **k)
            # A comment line the prefilter matches and _MD_LINK_RE does not.
            return text + f"\n<!-- {name} -->\n" if name not in text else text

        Path.read_text = always_admit
        try:
            unfiltered = agent.merge_page("entities/loser-page.md",
                                          "entities/survivor-page.md", dry_run=True)
        finally:
            Path.read_text = real_read

        self.assertEqual(sorted(filtered.get("repointed", [])),
                         sorted(unfiltered.get("repointed", [])),
                         "the prefiltered scan and an unfiltered one disagree about "
                         "which pages link to the loser")

    def test_a_dry_run_changes_nothing(self):
        before = self._snapshot()
        agent.merge_page("entities/loser-page.md", "entities/survivor-page.md",
                         dry_run=True)
        self.assertEqual(before, self._snapshot())

    def test_the_scan_does_not_resolve_once_per_link_in_the_wiki(self):
        """Counted, not timed. The decoys carry 400 links that cannot reach the loser."""
        calls = [0]
        real = os.path.realpath

        def spy(*a, **k):
            calls[0] += 1
            return real(*a, **k)

        os.path.realpath = spy
        try:
            agent.merge_page("entities/loser-page.md", "entities/survivor-page.md",
                             dry_run=True)
        finally:
            os.path.realpath = real
        decoy_links = 40 * 10
        self.assertLess(calls[0], decoy_links,
                        f"{calls[0]} realpath() calls for {decoy_links} decoy links — "
                        f"the scan is still resolving per link across the whole wiki")


class RenamePrefilterTest(unittest.TestCase):
    """rename_page carries the same loop and the same prefilter."""

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.ent = agent.WIKI_DIR / "entities"
        self.ent.mkdir(parents=True, exist_ok=True)
        (self.ent / "old-name.md").write_text(_page("Old Name", "Body."),
                                              encoding="utf-8")
        (self.ent / "linker.md").write_text(
            _page("Linker", "See [Old Name](../entities/old-name.md) for detail."),
            encoding="utf-8")
        for i in range(20):
            body = " ".join("Text [Linker](../entities/linker.md) words."
                            for _ in range(10))
            (self.ent / f"decoy-{i:03d}.md").write_text(_page(f"Decoy {i}", body),
                                                        encoding="utf-8")

    def test_the_inbound_link_is_still_repointed(self):
        out = agent.rename_page("wiki/entities/old-name.md",
                                "wiki/entities/new-name.md")
        self.assertEqual(out.get("repointed"), 1, out)
        body = (self.ent / "linker.md").read_text(encoding="utf-8")
        self.assertIn("new-name.md", body)
        self.assertNotIn("old-name.md", body)

    def test_the_decoys_are_untouched(self):
        agent.rename_page("wiki/entities/old-name.md", "wiki/entities/new-name.md")
        body = (self.ent / "decoy-000.md").read_text(encoding="utf-8")
        self.assertIn("[Linker](../entities/linker.md)", body)


if __name__ == "__main__":
    unittest.main()
