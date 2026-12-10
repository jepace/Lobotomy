"""The queue's worker thread must outlive one bad job.

Reported from a screenshot: **"6 articles queued"** in the badge, the chat not busy, and
every article in the list already finished. Those three cannot all be true of a healthy
queue — between jobs the worker takes the next one immediately, so "jobs waiting, nothing
running" is a sub-millisecond window, not a state you can photograph.

**A dead worker is silent, and that is what makes it expensive.** `_worker`'s `while True`
had no outer `try`. The inner one covered `stream_agent_turn`, and everything around it
did not: the tuple unpack, the lock block, `_save_pending`, `setup()`'s own error path,
`_cleanup`, `task_done`. One unexpected exception in any of them ended the thread — and
nothing says so. `submit` keeps accepting work, `status()` keeps counting it, the badge
keeps rendering a number, and not one job will ever run again until the server restarts.
The queue looks busy precisely because it is dead.

That is this project's oldest shape once more: **the defect and its own symptom are the
same thing.** A stalled queue and a full queue are indistinguishable from the outside,
which is why the recovery has to be loud — `log.exception` with the traceback — rather
than a quiet `continue`.

What the handler must do is fixed by what a crash leaves behind, and each piece has a
failure of its own if skipped:

- **Clear the running marker**, or `status()` reports a job in flight for ever and every
  row the browser disabled stays disabled.
- **Release the dedupe key**, or that article can never be wikified again — `drain` and
  `drop` release theirs for the same reason, and a leaked key is worse than the duplicate
  the key prevents.
- **Terminate the event stream**, or a browser tailing it hangs until the idle timeout
  instead of being told anything.
- **`task_done` in a `finally`**, or a crash that skipped it leaves `join()` waiting on
  that job for ever.

And `_abandon` wraps each step separately, because it runs only when something has already
gone wrong: a second failure there would propagate out of the handler and kill the thread
the handler exists to save.
"""
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki, parked_job_queue

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import job_queue as jq


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.addCleanup(self.w.__exit__, None, None, None)
        self.q = parked_job_queue(self.w.root)

    def _submit(self, name, **kw):
        return self.q.submit(None, "m", [{"role": "user", "content": name}], "sys",
                             key=f"ingest:{name}", **kw)[0]

    def _events(self, job_id):
        f = self.q._event_file(job_id)
        if not f.is_file():
            return []
        return [json.loads(ln) for ln in f.read_text(encoding="utf-8").splitlines()
                if ln.strip()]

    def _run_one(self, boom_at_setup=False):
        """Drive exactly one turn of the real worker loop on this thread.

        The worker blocks on `self._q.get()` for ever, so the loop is run with a sentinel
        that raises out of `get()` once the queued jobs are gone. That exception escapes
        deliberately — it is how the test gets control back — and it is NOT what is being
        tested: the assertions are all about the crash that happened inside the body.
        """
        class _Stop(Exception):
            pass

        real_get = self.q._q.get

        def _get():
            if self.q._q.qsize() == 0:
                raise _Stop()
            return real_get()

        with mock.patch.object(self.q._q, "get", _get):
            try:
                self.q._worker()
            except _Stop:
                pass


class TheWorkerSurvivesTest(_Base):
    def test_a_crash_in_the_body_does_not_stop_the_next_job(self):
        """The whole point. Two jobs, the first blows up in `setup()`'s caller path."""
        ran = []
        bad = self._submit("a.md", setup=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        good = self._submit("b.md", setup=lambda: ran.append("b"))
        with mock.patch.object(jq, "stream_agent_turn", create=True,
                               side_effect=lambda *a, **k: iter([])):
            self._run_one()
        self.assertEqual(ran, ["b"],
                         "the second job never ran — one bad job killed the worker")
        self.assertIsNone(self.q.status()["job_id"])

    def test_the_crash_is_logged_with_its_traceback(self):
        """A silent recovery turns a bug into a mystery. `log.exception`, not `continue`."""
        self._submit("a.md")
        with mock.patch.object(self.q, "_save_pending", side_effect=RuntimeError("boom")), \
             mock.patch.object(jq.log, "exception") as spy:
            self._run_one()
        self.assertTrue(spy.called, "the worker swallowed a crash without logging it")

    def test_the_running_marker_is_cleared(self):
        """Left set, `status()` reports a job in flight for ever and every disabled row
        in the browser stays disabled."""
        self._submit("a.md")
        with mock.patch.object(self.q, "_save_pending", side_effect=RuntimeError("boom")):
            self._run_one()
        st = self.q.status()
        self.assertFalse(st["running"])
        self.assertIsNone(st["job_id"])

    def test_the_dedupe_key_is_released(self):
        """A leaked key makes that article permanently un-wikifiable — worse than the
        duplicate the key exists to prevent, which is why `drain` and `drop` release
        theirs too."""
        self._submit("a.md")
        with mock.patch.object(self.q, "_save_pending", side_effect=RuntimeError("boom")):
            self._run_one()
        self.assertNotIn("ingest:a.md", self.q._keys)
        _jid, dup = self.q.submit(None, "m", [], "sys", key="ingest:a.md")
        self.assertFalse(dup, "the article could not be queued again after a crash")

    def test_the_event_stream_is_terminated(self):
        """A browser tailing this waits out the idle timeout otherwise."""
        jid = self._submit("a.md")
        with mock.patch.object(self.q, "_save_pending", side_effect=RuntimeError("boom")):
            self._run_one()
        kinds = [e["type"] for e in self._events(jid)]
        self.assertIn("done", kinds)
        self.assertEqual(kinds[-1], "done")

    def test_task_done_still_runs_after_a_crash(self):
        """In a `finally`. Skipped, `join()` waits on that job for ever."""
        self._submit("a.md")
        with mock.patch.object(self.q, "_save_pending", side_effect=RuntimeError("boom")):
            self._run_one()
        done = threading.Thread(target=self.q._q.join, daemon=True)
        done.start()
        done.join(timeout=2.0)
        self.assertFalse(done.is_alive(), "task_done was skipped — join() hangs for ever")


class TheRecoveryCannotCrashTest(_Base):
    """`_abandon` runs *because* something already failed, so it is the worst possible
    place for a second failure: it would propagate out and kill the thread it exists to
    keep alive. Each step is wrapped on its own."""

    def test_a_failure_releasing_the_key_does_not_propagate(self):
        self._submit("a.md")
        with mock.patch.object(self.q, "_release_key", side_effect=RuntimeError("nope")):
            self.q._abandon("whatever")        # must not raise

    def test_a_failure_writing_the_stream_does_not_propagate(self):
        with mock.patch.object(self.q, "_event_file",
                               side_effect=OSError("no such directory")):
            self.q._abandon("whatever")        # must not raise

    def test_abandoning_an_unknown_job_is_harmless(self):
        """The crash may have happened before the job was fully registered."""
        self.q._abandon("never-existed")


if __name__ == "__main__":
    unittest.main()
