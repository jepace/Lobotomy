"""The autolink after an MCP write runs on a thread, so the reply does not wait for it.

Reported by a curation client deleting a duplicate paragraph from `donald-trump.md`:
*"The call failed after a long wait. The tool may have run. The outcome is unknown."*

**The outcome was not unknown to the server.** `_replace_text` calls `_atomic_write` and
only then `_autolink_now` — deliberately, so a linking failure cannot lose the text — so
the edit was durable and snapshotted in history while the link pass ran on over 496,625
characters against 22,174 titles, and nginx answered before the route did. Verified after
the fact by counting: the duplicate was gone. The client was told the outcome was unknown
for work that had entirely succeeded, which is the worst available reply — it cannot tell
whether to retry, and on a page carrying several near-identical paragraphs a retry is how
you delete a second one.

This is `/save`'s fix one door along, and the argument is stronger here: that route had to
do its capture before it could answer, whereas this one has already finished the part the
reply describes.

What each test here is for:

  * **The text is on disk before the scope ends.** If that stopped being true this would
    be moving the write off the request, not the link, and a crash would lose an edit.
  * **The link still happens.** A deferral that quietly never runs is worse than a slow
    reply: the page would sit unlinked with nothing saying so.
  * **The scope is not on `_tl`.** `/api/mcp/replace` calls `init_session()` inside the
    request, which resets that thread-local — so a scope stored there would be dropped
    half way through and the link would run inline after all, restoring the exact stall.
  * **The page marker is always released.** Leave it set and `_spawn_autolink` never
    starts another pass for that page, so it silently stops being linked for the life of
    the process — the leaked-dedupe-key failure the job queue already documents.
  * **The thread is named.** A backgrounded pass outliving its temp wiki writes into the
    repository's real `wiki/`, and `TempWiki` compares on exit, which is too late. The
    name is what lets a test join it first.
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent

WRITE_KEY = "write-key-aaaa"


def join_link_threads(timeout=10):
    for t in threading.enumerate():
        if t.name == agent._LINK_THREAD:
            t.join(timeout)


class _Base(unittest.TestCase):
    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        self.w.page("entities/acme.md", title="Acme", type="entity",
                    body="# Acme\n\n## Overview\n\nAcme makes things.\n")
        self.w.page("entities/widget.md", title="Widget", type="entity",
                    body="# Widget\n\n## Overview\n\nA widget.\n")
        self.p = self.w.wiki / "entities/acme.md"
        agent._title_map_cache = None
        agent._link_pending.clear()

    def tearDown(self):
        # FIRST, before the temp wiki goes away: a pass still running would otherwise
        # resolve `wiki/...` against the restored real WIKI_DIR and write into the
        # repository. The harness's exit check happens after this thread would have run.
        join_link_threads()
        agent._link_pending.clear()
        self.w.__exit__(None, None, None)

    def body(self):
        return self.p.read_text(encoding="utf-8")

    def write_mentioning_widget(self):
        agent._atomic_write(self.p, self.body().replace(
            "Acme makes things.", "Acme makes things. A Widget is one."))
        agent._autolink_now(self.p)


class TheScopeTest(_Base):
    def test_the_text_is_on_disk_before_the_scope_ends(self):
        with agent.deferred_autolink() as queued:
            self.write_mentioning_widget()
            # the whole point: the write is already durable here
            self.assertIn("A Widget is one.", self.body())
            self.assertNotIn("](widget.md)", self.body())
            self.assertNotIn("../entities/widget.md", self.body())
            self.assertEqual(queued, ["entities/acme.md"])

    def test_the_page_is_linked_once_the_thread_runs(self):
        with agent.deferred_autolink():
            self.write_mentioning_widget()
        join_link_threads()
        self.assertIn("widget.md", self.body(),
                      "the deferred pass never linked the page")

    def test_outside_the_scope_linking_is_still_inline(self):
        self.write_mentioning_widget()
        self.assertIn("widget.md", self.body(),
                      "an ordinary write must still link before it returns")

    def test_the_scope_is_restored_when_it_ends(self):
        self.assertFalse(agent._in_deferred_autolink())
        with agent.deferred_autolink():
            self.assertTrue(agent._in_deferred_autolink())
        self.assertFalse(agent._in_deferred_autolink())

    def test_the_scope_is_restored_after_an_exception(self):
        with self.assertRaises(RuntimeError):
            with agent.deferred_autolink():
                raise RuntimeError("boom")
        self.assertFalse(agent._in_deferred_autolink())

    def test_init_session_does_not_drop_the_scope(self):
        # The route calls init_session() inside the request. A scope kept on _tl would be
        # cleared here and the link would run inline, which is the stall being removed.
        with agent.deferred_autolink():
            agent.init_session(inbox_path="raw/x.md", inbox_url="http://x/")
            self.assertTrue(agent._in_deferred_autolink(),
                            "init_session() cleared the deferral scope")

    def test_it_is_thread_local(self):
        seen = []
        with agent.deferred_autolink():
            t = threading.Thread(target=lambda: seen.append(agent._in_deferred_autolink()))
            t.start()
            t.join()
        self.assertEqual(seen, [False],
                         "the scope leaked to another thread, which would defer an "
                         "ingest's linking and leave its pages unlinked")


class TheWorkerTest(_Base):
    def test_a_failing_pass_releases_the_page(self):
        # log.exception is the intended behaviour here — a dead worker that left its
        # marker looks exactly like a running one — but its traceback in a green run reads
        # as a failure, so it is silenced for this test only.
        with mock.patch.object(agent.log, "exception"), \
                mock.patch.object(agent, "_autolink", side_effect=OSError("nope")):
            agent._spawn_autolink("entities/acme.md")
            join_link_threads()
        self.assertEqual(agent._link_pending, {},
                         "a crashed pass left its marker, so this page can never be "
                         "linked again for the life of the process")

    def test_a_failing_pass_is_logged_rather_than_swallowed(self):
        with mock.patch.object(agent.log, "exception") as spy, \
                mock.patch.object(agent, "_autolink", side_effect=OSError("nope")):
            agent._spawn_autolink("entities/acme.md")
            join_link_threads()
        self.assertTrue(spy.called,
                        "a link pass that died left no trace; the page is saved but "
                        "unlinked and nothing says so")

    def test_a_second_request_while_one_runs_does_not_stack_a_thread(self):
        release, started = threading.Event(), threading.Event()
        calls = []

        def slow(args):
            calls.append(args["path"])
            started.set()
            release.wait(5)
            return ""

        with mock.patch.object(agent, "_autolink", side_effect=slow):
            agent._spawn_autolink("entities/acme.md")
            self.assertTrue(started.wait(5))
            before = sum(1 for t in threading.enumerate() if t.name == agent._LINK_THREAD)
            agent._spawn_autolink("entities/acme.md")
            after = sum(1 for t in threading.enumerate() if t.name == agent._LINK_THREAD)
            self.assertEqual(before, after,
                             "a client editing one page repeatedly stacked a thread per edit")
            self.assertTrue(agent._link_pending.get("entities/acme.md"),
                            "the second request was dropped rather than marked dirty")
            release.set()
            join_link_threads()
        # the dirty flag means the running pass goes round once more, so the edit that
        # arrived mid-pass is still linked
        self.assertEqual(len(calls), 2, f"expected a second pass, got {calls}")
        self.assertEqual(agent._link_pending, {})

    def test_two_different_pages_each_get_a_pass(self):
        seen = []
        with mock.patch.object(agent, "_autolink", side_effect=lambda a: seen.append(a["path"])):
            agent._spawn_autolink("entities/acme.md")
            agent._spawn_autolink("entities/widget.md")
            join_link_threads()
        self.assertEqual(sorted(seen),
                         ["wiki/entities/acme.md", "wiki/entities/widget.md"])

    def test_the_thread_is_named_so_a_test_can_join_it(self):
        src = (Path(agent.__file__)).read_text(encoding="utf-8")
        self.assertIn("name=_LINK_THREAD", src,
                      "an anonymous thread cannot be joined, and one outliving a temp "
                      "wiki writes into the repository's real wiki/")


class TheRouteTest(unittest.TestCase):
    """The reply comes back without waiting for the link pass."""

    def setUp(self):
        self.w = TempWiki()
        self.w.__enter__()
        import serve
        self.serve = serve
        self._saved = (serve.WIKI_DIR, serve.RAW_DIR, serve.REPO_ROOT)
        serve.WIKI_DIR, serve.RAW_DIR = self.w.wiki, self.w.raw
        serve.REPO_ROOT = agent.REPO_ROOT
        self.c = serve.app.test_client()
        self.w.page("entities/acme.md", title="Acme", type="entity",
                    body="# Acme\n\n## Overview\n\nAcme makes things. A duplicate line.\n")
        self.w.page("entities/widget.md", title="Widget", type="entity",
                    body="# Widget\n\n## Overview\n\nA widget.\n")
        agent._title_map_cache = None
        agent._link_pending.clear()
        self._patch = mock.patch.object(
            serve, "_api_key", side_effect=lambda name="push_key": WRITE_KEY)
        self._patch.start()

    def tearDown(self):
        join_link_threads()
        agent._link_pending.clear()
        self._patch.stop()
        self.serve.WIKI_DIR, self.serve.RAW_DIR, self.serve.REPO_ROOT = self._saved
        self.w.__exit__(None, None, None)

    def post(self, path, body):
        return self.c.post(path, json=body,
                           headers={"Authorization": f"Bearer {WRITE_KEY}"})

    def test_replace_answers_and_says_the_link_is_deferred(self):
        r = self.post("/api/mcp/replace",
                      {"path": "wiki/entities/acme.md",
                       "old_text": " A duplicate line.", "new_text": ""})
        self.assertEqual(r.status_code, 200, r.get_json())
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertIn("background", body["autolink"])
        page = (self.w.wiki / "entities/acme.md").read_text(encoding="utf-8")
        self.assertNotIn("A duplicate line.", page,
                         "the edit must be on disk by the time the route answers")

    def test_write_answers_and_says_the_link_is_deferred(self):
        r = self.post("/api/mcp/write",
                      {"path": "wiki/entities/acme.md",
                       "content": '---\ntitle: "Acme"\ntype: entity\ncreated: 2026-01-01\n'
                                  'updated: 2026-01-01\n---\n\n# Acme\n\n## Overview\n\n'
                                  'Acme makes things. A Widget is one.\n'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertIn("background", r.get_json()["autolink"])
        page = (self.w.wiki / "entities/acme.md").read_text(encoding="utf-8")
        self.assertIn("A Widget is one.", page)
        join_link_threads()
        self.assertIn("widget.md",
                      (self.w.wiki / "entities/acme.md").read_text(encoding="utf-8"),
                      "the deferred pass never linked the rewritten page")


if __name__ == "__main__":
    unittest.main()
