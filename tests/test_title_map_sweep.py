"""title_map_sweep() — CLAUDE.md "The autolinker": the mtime backstop stat()s every page
on every cache hit, which is cheap once and quadratic over a whole-wiki relink.

This module pins the suppression's SOUNDNESS ARGUMENT, not just its speed:

  - outside the sweep, a bypass write is still caught on the very next call;
  - inside it, _atomic_write still invalidates on a title change and still vets a
    body-only write, which is the reason suppressing the scan is safe at all;
  - relink_all really runs inside it (an unexercised call site silently un-applies a
    scoping fix — the lesson CLAUDE.md records for heal_pages(only=...));
  - it is thread-local, so a sweep on the job-queue worker cannot switch the backstop
    off for a page view being served next to it.
"""
import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWikiTestCase

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


def _bypass_retitle(p: Path, old: str, new: str) -> None:
    """Rewrite a page's title WITHOUT going through _atomic_write, visibly to the scan."""
    time.sleep(0.01)
    p.write_text(p.read_text(encoding="utf-8").replace(f'title: "{old}"', f'title: "{new}"'),
                 encoding="utf-8")
    t = time.time() + 5
    os.utime(p, (t, t))


class SweepScope(TempWikiTestCase):

    def test_the_flag_is_off_by_default(self):
        self.assertFalse(agent._in_title_map_sweep())

    def test_the_scope_restores_the_previous_value(self):
        with agent.title_map_sweep():
            self.assertTrue(agent._in_title_map_sweep())
        self.assertFalse(agent._in_title_map_sweep())

    def test_the_scope_restores_on_an_exception(self):
        # write_reason's rule: a leaked flag would disable the backstop for every write
        # this thread makes afterwards, which is the failure that is impossible to notice.
        with self.assertRaises(RuntimeError):
            with agent.title_map_sweep():
                raise RuntimeError("boom")
        self.assertFalse(agent._in_title_map_sweep())

    def test_nesting_does_not_end_the_outer_scope_early(self):
        with agent.title_map_sweep():
            with agent.title_map_sweep():
                self.assertTrue(agent._in_title_map_sweep())
            self.assertTrue(agent._in_title_map_sweep())
        self.assertFalse(agent._in_title_map_sweep())

    def test_the_suppression_is_thread_local(self):
        # A relink on the job-queue worker must not stop an ingest or a page view on
        # another thread from noticing a page that changed under it.
        seen = []
        with agent.title_map_sweep():
            t = threading.Thread(target=lambda: seen.append(agent._in_title_map_sweep()))
            t.start()
            t.join()
        self.assertEqual(seen, [False], "the sweep leaked into another thread")


class TheBackstopStillWorksOutsideTheSweep(TempWikiTestCase):

    def test_a_bypass_write_is_still_caught_on_the_very_next_call(self):
        # The pinned behaviour the suppression must not weaken anywhere but inside the
        # scope. test_autolink_caches covers this too; it is repeated here because this
        # change is the one that could break it.
        p = self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        _bypass_retitle(p, "Foo", "Baz")
        titles = {t for t, _ in agent._build_title_map()}
        self.assertIn("Baz", titles)
        self.assertNotIn("Foo", titles)

    def test_the_scan_skips_index_pages_and_non_markdown(self):
        self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        cache_before = agent._title_map_cache
        d = agent.WIKI_DIR / "entities"
        for name in ("index.md", "notes.txt", ".hidden"):
            f = d / name
            f.write_text("whatever\n", encoding="utf-8")
            t = time.time() + 5
            os.utime(f, (t, t))
        # None of those can change a title, so none may force a rebuild.
        self.assertIs(agent._build_title_map(), cache_before)

    def test_a_missing_subdirectory_is_not_an_error(self):
        self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        for sub in ("concepts", "synthesis", "sources"):
            d = agent.WIKI_DIR / sub
            if d.is_dir():
                for f in d.iterdir():
                    f.unlink()
                d.rmdir()
        self.assertTrue(agent._build_title_map())


class InsideTheSweep(TempWikiTestCase):

    def test_a_bypass_write_is_deliberately_not_noticed(self):
        # The one behaviour this change gives up, pinned so it is a declared trade rather
        # than an accident. CLAUDE.md states it; this is what makes that statement true.
        p = self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        _bypass_retitle(p, "Foo", "Baz")
        with agent.title_map_sweep():
            titles = {t for t, _ in agent._build_title_map()}
            self.assertIn("Foo", titles, "the scan ran inside the sweep")
            self.assertNotIn("Baz", titles)
        # ...and it is picked up as soon as the sweep ends.
        titles = {t for t, _ in agent._build_title_map()}
        self.assertIn("Baz", titles)

    def test_a_title_change_through_atomic_write_still_invalidates(self):
        # This is the soundness argument: the cache stays correct inside the sweep because
        # the WRITING path maintains it. If this ever stopped holding, the suppression
        # would be unsafe rather than merely stale.
        p = self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        with agent.title_map_sweep():
            agent._atomic_write(p, p.read_text(encoding="utf-8")
                                .replace('title: "Foo"', 'title: "Renamed"'))
            self.assertIsNone(agent._title_map_cache,
                              "_atomic_write must still invalidate inside a sweep")
            titles = {t for t, _ in agent._build_title_map()}
        self.assertIn("Renamed", titles)
        self.assertNotIn("Foo", titles)

    def test_a_body_only_write_through_atomic_write_keeps_the_cache(self):
        p = self.w.page("entities/foo.md", title="Foo", type="entity", body="## Overview\n\nX.\n")
        agent._build_title_map()
        cache_before = agent._title_map_cache
        with agent.title_map_sweep():
            agent._atomic_write(p, p.read_text(encoding="utf-8").replace("X.", "X revised."))
            self.assertIs(agent._build_title_map(), cache_before)


class TheScanIsActuallySkipped(TempWikiTestCase):
    """Counts syscalls rather than timing them — the complexity is what regressed, and
    wall-clock is flaky on someone else's disk (CLAUDE.md, test_inbox_listing)."""

    def _count_scandir(self, fn):
        calls = []
        real = os.scandir

        def spy(*a, **kw):
            calls.append(a[0] if a else None)
            return real(*a, **kw)

        os.scandir = spy
        try:
            fn()
        finally:
            os.scandir = real
        return len(calls)

    def setUp(self):
        super().setUp()
        for i in range(5):
            self.w.page(f"entities/p{i}.md", title=f"P{i}", type="entity",
                        body="## Overview\n\nX.\n")
        agent._build_title_map()

    def test_a_cache_hit_outside_the_sweep_walks_the_wiki(self):
        n = self._count_scandir(agent._build_title_map)
        self.assertGreater(n, 0, "the backstop is not scanning at all")

    def test_a_cache_hit_inside_the_sweep_walks_nothing(self):
        with agent.title_map_sweep():
            n = self._count_scandir(agent._build_title_map)
        self.assertEqual(n, 0, "the sweep is still paying for the backstop scan")

    def test_the_saving_does_not_grow_with_the_number_of_pages(self):
        for i in range(60):
            self.w.page(f"concepts/c{i}.md", title=f"C{i}", type="concept",
                        body="## Definition\n\nX.\n")
        agent._title_map_cache = None
        agent._build_title_map()
        with agent.title_map_sweep():
            self.assertEqual(self._count_scandir(agent._build_title_map), 0)


class TheCallSiteIsWiredUp(TempWikiTestCase):
    """CLAUDE.md: reverting the scoped heal_pages call site broke nothing, because the
    RESULT is identical and only the cost differs. The same is true here, so the real
    sweep has to be driven rather than the context manager alone."""

    def test_relink_all_runs_inside_the_sweep(self):
        for i in range(4):
            self.w.page(f"entities/p{i}.md", title=f"Subject {i}", type="entity",
                        body="## Overview\n\nSomething about Subject 0 here.\n")
        seen = []
        real = agent._build_title_map

        def spy():
            seen.append(agent._in_title_map_sweep())
            return real()

        agent._build_title_map = spy
        try:
            agent.relink_all()
        finally:
            agent._build_title_map = real
        self.assertTrue(seen, "relink_all never consulted the title map")
        self.assertTrue(all(seen),
                        "relink_all is paying the per-page backstop scan: "
                        f"{seen.count(False)} of {len(seen)} calls were outside the sweep")

    def test_the_sweep_does_not_leak_past_relink_all(self):
        self.w.page("entities/p.md", title="Subject", type="entity", body="## Overview\n\nX.\n")
        agent.relink_all()
        self.assertFalse(agent._in_title_map_sweep())


if __name__ == "__main__":
    unittest.main()
