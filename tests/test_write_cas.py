"""A slow link pass must not lay a stale copy of a page over an edit that landed during it.

Reported mid-cleanup, against a 500,000-character `donald-trump.md`:

    of the 27 writes I just made, 13 stuck and 14 were silently undone. Every one
    reported success... The Iran section is byte-identical to before, even though the
    tool said it replaced 225 characters with 545... The page size sometimes goes *up*
    after a deletion.

The client's own diagnosis was a second worker with a cached copy, which is close and was
wrong in the detail: the server is ONE process (`app.run(threaded=True)`) with no page
cache. The second writer was the deferred autolink thread I had shipped days before.

**Every writer here is a read-modify-write of the WHOLE page**, and `_autolink` reads at
the top and writes at the bottom — ninety seconds later on that page, against 22,174
titles. Any `replace_passage` landing in between was overwritten by the pre-edit text,
newly linked. That accounts for all three symptoms exactly: the edit reverts, the report of
it was true when made, and a DELETION makes the page bigger because the deleted text comes
back with links added.

**CLAUDE.md's safety argument for the deferral was false, and it is worth keeping why.** It
said *"`_autolink` re-reads the page from disk rather than working from a snapshot, so a
pass that starts before a later edit picks that edit up"* — true of the read at the START
and false for the ninety seconds after it, which is the whole race. And *"an edit's own
`_atomic_write` is last — so the loser is the link pass"*: backwards on precisely the page
where the pass is slow, because there the link pass writes last every time.

**What made it invisible until deferral is that the inline pass serialized it.** A single
client is serial, so while the link ran inside the request its next call could not begin.
Deferring removed the only thing protecting the text.
"""
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.w.page("entities/acme.md", title="Acme", type="entity",
                    body="## Overview\n\nAcme makes things.\n\n## Detail\n\nA paragraph about the Widget.\n")
        self.p = self.w.wiki / "entities/acme.md"

    def read(self):
        return self.p.read_text(encoding="utf-8")


class CompareAndSwapTest(_Base):
    def test_a_stale_expect_is_refused(self):
        stale = self.read()
        agent._atomic_write(self.p, stale + "\nAn edit landed.\n")
        landed = self.read()
        with self.assertRaises(agent.StaleWriteError):
            agent._atomic_write(self.p, stale + "\nLinked from the OLD text.\n",
                                expect=stale)
        self.assertEqual(self.read(), landed,
                         "the stale write was refused but still reached disk")

    def test_the_refusal_says_both_sizes(self):
        stale = self.read()
        agent._atomic_write(self.p, stale + "x")
        with self.assertRaises(agent.StaleWriteError) as cm:
            agent._atomic_write(self.p, stale, expect=stale)
        self.assertIn(str(len(stale)), str(cm.exception))

    def test_a_matching_expect_writes(self):
        cur = self.read()
        agent._atomic_write(self.p, cur + "\nFine.\n", expect=cur)
        self.assertIn("Fine.", self.read())

    def test_no_expect_is_last_write_wins(self):
        """The old behaviour, kept deliberately: a revert, a create and a frontmatter-only
        edit that re-reads immediately before writing are not rebuilding the page from an
        earlier read, and making them CAS would refuse writes that are perfectly safe."""
        agent._atomic_write(self.p, "## Overview\n\nOne.\n")
        agent._atomic_write(self.p, "## Overview\n\nTwo.\n")
        self.assertIn("Two.", self.read())

    def test_a_refused_write_records_no_revision(self):
        """`_snapshot_version` runs inside the write, so a CAS that fires must not reach
        it — otherwise page history fills with revisions for writes that never landed, and
        the one store that can recover a lost edit is the thing burying it."""
        stale = self.read()
        agent._atomic_write(self.p, stale + "x")
        before = len(agent.page_history(self.p))
        with self.assertRaises(agent.StaleWriteError):
            agent._atomic_write(self.p, stale, expect=stale)
        self.assertEqual(len(agent.page_history(self.p)), before)

    def test_a_missing_file_compares_as_empty(self):
        """A page deleted under a pass is a change like any other: the pass must not
        recreate it from its own stale copy."""
        stale = self.read()
        self.p.unlink()
        with self.assertRaises(agent.StaleWriteError):
            agent._atomic_write(self.p, stale, expect=stale)
        self.assertFalse(self.p.exists())


class TheReportedBugTest(_Base):
    """Drives the real `_autolink` with an edit landing mid-pass."""

    def _link_with_edit_midway(self, edit):
        """Run a real autolink, writing `edit` to the page after it has read but before it
        writes. `_build_title_regex` is the hook because it is called per candidate title
        inside the loop, which is necessarily after the read."""
        self.w.page("entities/widget.md", title="Widget", type="entity",
                    body="## Overview\n\nA widget.\n")
        agent._title_map_cache = None
        real = agent._build_title_regex
        state = {"done": False}

        def once(*a, **kw):
            if not state["done"]:
                state["done"] = True
                agent._atomic_write(self.p, edit)
            return real(*a, **kw)

        with mock.patch.object(agent, "_build_title_regex", once):
            out = agent._autolink({"path": "wiki/entities/acme.md"})
        self.assertTrue(state["done"], "the fixture never reached the hook: no title was "
                                       "a candidate, so nothing was linked and this test "
                                       "proves nothing")
        return out

    def test_an_edit_during_the_pass_survives(self):
        edit = self.read().replace("A paragraph about the Widget.", "REPLACED.")
        self._link_with_edit_midway(edit)
        self.assertIn("REPLACED.", self.read())
        self.assertNotIn("A paragraph about", self.read())

    def test_a_DELETION_during_the_pass_is_not_undone(self):
        """The sharpest form of the report: the page grew after a deletion, because the
        deleted text came back with links added."""
        edit = self.read().replace(
            "\n## Detail\n\nA paragraph about the Widget.\n", "\n")
        before = len(edit)
        self._link_with_edit_midway(edit)
        self.assertNotIn("A paragraph about", self.read())
        self.assertLessEqual(len(self.read()), before,
                             "the page got BIGGER after a deletion — the stale link pass "
                             "restored the deleted text")

    def test_the_pass_says_it_was_superseded_rather_than_claiming_success(self):
        out = self._link_with_edit_midway(self.read().replace("A paragraph about the Widget.", "X."))
        self.assertIn("superseded", out.lower())


class DeferredRetryTest(_Base):
    """A lost CAS inside a deferred pass must be retried, or the page keeps its text and
    silently stops being linked — which trades a loud bug for a quiet one."""

    def test_a_lost_race_marks_the_page_dirty(self):
        rel = "entities/acme.md"
        with agent._link_lock:
            agent._link_pending[rel] = False
        self.addCleanup(lambda: agent._link_pending.pop(rel, None))
        agent._mark_link_dirty(rel)
        with agent._link_lock:
            self.assertTrue(agent._link_pending[rel])

    def test_marking_a_page_no_worker_holds_starts_nothing(self):
        agent._mark_link_dirty("entities/not-running.md")
        with agent._link_lock:
            self.assertNotIn("entities/not-running.md", agent._link_pending)


class ReplacePassageTest(_Base):
    def test_a_stale_replace_is_refused_rather_than_reverting(self):
        agent.init_session()
        content = self.read()
        real = agent._atomic_write

        def racing(p, c, expect=None):
            if expect is not None:
                real(p, content.replace("Acme makes things.", "SOMEBODY ELSE WROTE THIS."))
                return real(p, c, expect=expect)
            return real(p, c, expect=expect)

        with mock.patch.object(agent, "_atomic_write", racing):
            out = agent._replace_text({"path": "wiki/entities/acme.md",
                                       "old_text": "A paragraph about the Widget.",
                                       "new_text": "Mine."})
        self.assertIn("Not replaced", out)
        self.assertIn("nothing was lost", out.lower())
        self.assertIn("SOMEBODY ELSE WROTE THIS.", self.read())
        self.assertNotIn("Mine.", self.read())


class ConcurrencyTest(_Base):
    def test_two_real_threads_cannot_both_win(self):
        """The lock is what makes the CAS a CAS: compare and rename happen together, so
        without it this would only narrow the window rather than close it."""
        stale = self.read()
        results = []

        def writer(tag):
            try:
                agent._atomic_write(self.p, stale + f"\n{tag}\n", expect=stale)
                results.append(("ok", tag))
            except agent.StaleWriteError:
                results.append(("refused", tag))

        ts = [threading.Thread(target=writer, args=(f"t{i}",)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sum(1 for r, _ in results if r == "ok"), 1,
                         f"exactly one writer may win: {results}")


if __name__ == "__main__":
    unittest.main()
