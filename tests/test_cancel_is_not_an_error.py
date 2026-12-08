"""Stopping a job on purpose is not an ingest failure.

Reported after pressing Clear Queue:

    Error: Queue cleared before this job started — the article is still in the reading list.
    Ingest failed — no wiki page was created. Check errors above.

*"thats not an error, its what i said."* — correct. The text is accurate about the
mechanism and wrong in register, and its last clause sends you looking for a problem that
does not exist. This project's principle 4 in the UI: a message must name a move that
works, and "check errors above" names none when the error above is your own instruction.

**Three deliberate stops, and all three lied the same way.** The report named one. Reading
it found that `{"type": "cancelled"}` was ALREADY emitted by both agent loops when a
RUNNING job is cancelled (`agent.py`, two sites) and read by the worker to decide whether
to call `on_done` — and **neither template handled it**, so a cancel fell through to the
same "Ingest failed — check errors above". `drain()` and `drop()` wrote `type: error` for
what is equally deliberate. So the fix is to use a vocabulary that already existed rather
than add to it:

    drain()  Clear Queue      error -> cancelled
    drop()   one job, /queue  error -> cancelled
    cancel() the running job  already cancelled; the templates ignored it

**Both renderers, always.** `inbox.html` and `reader.html` tail the same event stream and
each has its own copy of this loop, so a type handled in one and not the other reports a
stop as a failure on whichever page you happened to be looking at. That is this project's
oldest UI shape, and these tests assert the pair rather than one of them.

The assertions are structural because the behaviour lives in template JavaScript the
Python suite cannot execute: what is pinned is that neither renderer can reach the failure
text on a cancellation, and that the queue writes a type the renderers actually handle —
which is the half that would silently come apart if someone renamed the event.
"""
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki, parked_job_queue

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "tools" / "templates"


class TheQueueEmitsACancellationTest(unittest.TestCase):
    """The server half: a job removed before it ran says so as `cancelled`."""

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)

    def _events(self, q, job_id):
        return [json.loads(ln) for ln in
                q._event_file(job_id).read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_clearing_the_queue_writes_cancelled_not_error(self):
        q = parked_job_queue(self.w.root)
        jid, _dup = q.submit(None, "m", [{"role": "user", "content": "x"}], "sys")
        self.assertEqual(q.drain(), 1)
        kinds = [e["type"] for e in self._events(q, jid)]
        self.assertIn("cancelled", kinds)
        self.assertNotIn("error", kinds,
                         "Clear Queue reported the user's own instruction as an error")
        self.assertEqual(kinds[-1], "done", "the stream must still terminate")

    def test_dropping_one_job_writes_cancelled_not_error(self):
        """Same register: dropping one from /queue is as deliberate as clearing all."""
        q = parked_job_queue(self.w.root)
        jid, _dup = q.submit(None, "m", [{"role": "user", "content": "x"}], "sys")
        self.assertTrue(q.drop(jid))
        kinds = [e["type"] for e in self._events(q, jid)]
        self.assertIn("cancelled", kinds)
        self.assertNotIn("error", kinds)

    def test_the_cancellation_says_the_article_is_still_there(self):
        """The one fact that decides what to do next: nothing was lost."""
        q = parked_job_queue(self.w.root)
        jid, _dup = q.submit(None, "m", [{"role": "user", "content": "x"}], "sys")
        q.drain()
        msg = next(e["content"] for e in self._events(q, jid)
                   if e["type"] == "cancelled")
        self.assertIn("reading list", msg)


class BothRenderersHandleItTest(unittest.TestCase):
    """The browser half, asserted on both copies at once.

    These are structural checks over the shipped templates. That is weaker than running
    the code and it is what is available: the alternative — asserting on one renderer and
    trusting the other — is the exact failure this class exists to prevent.
    """

    PAGES = ("inbox.html", "reader.html")

    def _src(self, name):
        return (TEMPLATES / name).read_text(encoding="utf-8")

    def test_both_handle_the_cancelled_event(self):
        for name in self.PAGES:
            with self.subTest(template=name):
                src = self._src(name)
                self.assertIn("ev.type === 'cancelled'", src,
                              f"{name} ignores `cancelled`, so a stop falls through to "
                              f"the failure branch")

    def test_neither_calls_a_cancellation_a_failure(self):
        """The reported bug, pinned in both places.

        The failure line must be guarded by the cancelled flag. Asserting merely that the
        flag EXISTS somewhere would pass with the guard deleted — the trap this project
        has recorded repeatedly — so this requires the conditional at the failure site.
        """
        for name in self.PAGES:
            with self.subTest(template=name):
                src = self._src(name)
                m = re.search(r"if \(!ingestedFlag\) \{(.*?)\n\s*btn\.disabled",
                              src, re.DOTALL)
                self.assertIsNotNone(
                    m, f"{name}: could not find the not-ingested branch — this test has "
                       f"stopped reaching the code it names")
                branch = m.group(1)
                self.assertIn("cancelledFlag", branch,
                              f"{name}: the 'Ingest failed' line is unconditional, so a "
                              f"cancellation still reports as a failure")
                self.assertIn("Ingest failed", branch,
                              f"{name}: a genuine failure must still say so")

    def test_the_cancelled_branch_sets_the_flag(self):
        """A handler that renders a notice and does not set the flag looks correct and
        changes nothing about the line underneath it."""
        for name in self.PAGES:
            with self.subTest(template=name):
                src = self._src(name)
                i = src.index("ev.type === 'cancelled'")
                self.assertIn("cancelledFlag = true", src[i:i + 400])

    def test_a_cancellation_is_not_rendered_red(self):
        """Colour carries meaning on these pages: red is destructive, green is a state.
        A stop the user asked for is neither."""
        for name in self.PAGES:
            with self.subTest(template=name):
                src = self._src(name)
                i = src.index("ev.type === 'cancelled'")
                self.assertNotIn("prog-error", src[i:i + 400],
                                 f"{name}: a cancellation is rendered as an error")
                self.assertIn(".prog-note", src, f"{name}: prog-note has no CSS rule")

    def test_the_default_covers_a_cancelled_event_with_no_content(self):
        """`agent.py` yields a bare `{"type": "cancelled"}` when a RUNNING job stops — no
        `content` — so a renderer interpolating it directly prints 'undefined'."""
        for name in self.PAGES:
            with self.subTest(template=name):
                src = self._src(name)
                i = src.index("ev.type === 'cancelled'")
                self.assertIn("ev.content ||", src[i:i + 400])


class TheRunningJobStillEmitsItTest(unittest.TestCase):
    """The templates now depend on `agent.py` spelling it this way; pin the producer.

    Renaming that event would make every cancellation report as a failure again, and
    nothing else in the suite would notice.
    """

    def test_the_agent_loops_yield_cancelled(self):
        src = (REPO / "tools" / "agent.py").read_text(encoding="utf-8")
        n = src.count('{"type": "cancelled"}')
        self.assertGreaterEqual(
            n, 2, "both agent loops must yield `cancelled` — which loop serves a round "
                  "depends on whether a browser is watching, so one is not enough")


if __name__ == "__main__":
    unittest.main()
