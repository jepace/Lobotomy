"""auth.py's files follow the temp wiki, and the suite no longer borrows a real account.

**`tools/auth.py` built its three paths at import** — `wiki/.user.json`,
`.tokens.json`, `.login_log.json` — from a `WIKI_DIR` computed from its own location, and
nothing rebound it. That is the captured-path trap CLAUDE.md documents, except that here
there was no seam at all, so this was the one module `TempWiki` could not reach. It cost
two different things:

  * **Writes escaped isolation.** Any test touching settings or the account wrote the
    repository's real file. Measured, not theorised: a smoke test of the MCP endpoint put
    two API keys into the developer's own account, and the harness's exit check is what
    caught it.
  * **The suite could not CREATE auth state**, so every route behind `require_login`
    silently depended on a gitignored file a developer happens to have. On a fresh
    container that was **132 failures and 9 errors** with nothing wrong with the code.
    CLAUDE.md recorded it as 92 when first seen, then 109; the number grows with every
    test added, because it is "how many tests touch a protected route".

Both halves are fixed by the same change — paths resolved at call time — and this module
pins the properties rather than the spelling, because the point is not that a helper
exists but that nothing outside the temp tree is touched and that protected routes work
with no developer artifact present.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import auth

REAL_WIKI = Path(__file__).resolve().parent.parent / "wiki"


class PathsFollowTheRebindTest(unittest.TestCase):
    def test_the_three_files_resolve_inside_the_temp_wiki(self):
        with TempWiki() as w:
            for got in (auth._user_file(), auth._tokens_file(), auth._log_file()):
                with self.subTest(got=got):
                    self.assertTrue(
                        str(got).startswith(str(w.wiki)),
                        f"{got} is outside the temp wiki — a path captured at import")

    def test_the_global_is_restored_afterwards(self):
        """A leaked rebind points every later test at a deleted directory, and `_read`
        swallows FileNotFoundError — so the symptom would be "the account vanished"
        rather than an error naming the cause."""
        before = auth.WIKI_DIR
        with TempWiki():
            pass
        self.assertEqual(auth.WIKI_DIR, before)

    def test_it_is_restored_even_when_the_body_raises(self):
        before = auth.WIKI_DIR
        w = TempWiki()
        w.__enter__()
        w.__exit__(RuntimeError, RuntimeError("boom"), None)
        self.assertEqual(auth.WIKI_DIR, before)

    def test_writing_settings_does_not_touch_the_real_tree(self):
        """The exact thing that happened: an API key written into the developer's own
        account file by a test."""
        real = REAL_WIKI / ".user.json"
        before = real.read_bytes() if real.exists() else None
        with TempWiki():
            auth.update_settings({"api_mcp_key": "temp-only"})
            self.assertEqual(auth.get_settings()["api_mcp_key"], "temp-only")
        after = real.read_bytes() if real.exists() else None
        self.assertEqual(before, after, "a test wrote the repository's real .user.json")

    def test_a_login_attempt_does_not_touch_the_real_tree(self):
        """`.login_log.json` was the quieter half of the same bug."""
        real = REAL_WIKI / ".login_log.json"
        before = real.read_bytes() if real.exists() else None
        with TempWiki() as w:
            auth.record_attempt(False)
            self.assertTrue((w.wiki / ".login_log.json").exists())
        after = real.read_bytes() if real.exists() else None
        self.assertEqual(before, after)


class TheHarnessSuppliesTheAccountTest(unittest.TestCase):
    def test_an_account_exists_by_default(self):
        with TempWiki():
            self.assertTrue(auth.user_exists())
            self.assertEqual(auth.get_user()["email"], harness.TEST_EMAIL)

    def test_the_account_is_verified_and_usable(self):
        """Written directly rather than through create_user — same fields, one scrypt per
        process instead of one per test. If the shapes drift, this is what notices."""
        with TempWiki():
            self.assertTrue(auth.get_user()["verified"])
            # authenticate returns (ok, message). Asserting on the TUPLE is how the
            # positive case passed trivially — a non-empty tuple is always truthy — so
            # both halves read the flag.
            ok, _ = auth.authenticate(harness.TEST_EMAIL, harness.TEST_PASSWORD)
            self.assertTrue(ok)
            bad, _ = auth.authenticate(harness.TEST_EMAIL, "wrong")
            self.assertFalse(bad)

    def test_the_fields_match_what_a_real_signup_writes(self):
        """create_user is the production path; a harness account missing a field it writes
        would make every test run against a shape that cannot occur."""
        with TempWiki(account=False):
            auth.create_user("real@example.invalid", "a-real-password")
            real_fields = set(auth.get_user())
        self.assertEqual(real_fields, set(harness._test_account()))

    def test_account_False_leaves_the_first_run_state(self):
        """The setup flow has no coverage at all today; this is the seam for it."""
        with TempWiki(account=False):
            self.assertFalse(auth.user_exists())

    def test_a_protected_route_works_with_no_developer_artifact(self):
        """The whole point. This is what 132 fresh-container failures looked like."""
        with TempWiki() as w:
            import serve
            saved = (serve.WIKI_DIR, serve.RAW_DIR)
            serve.WIKI_DIR, serve.RAW_DIR = w.wiki, w.raw
            try:
                c = serve.app.test_client()
                with c.session_transaction() as s:
                    s["logged_in"] = True
                r = c.get("/settings")
                self.assertEqual(r.status_code, 200)
                self.assertNotIn("needs setting up", r.get_data(as_text=True))
            finally:
                serve.WIKI_DIR, serve.RAW_DIR = saved

    def test_each_temp_wiki_gets_its_own_account(self):
        """Not shared state between tests: settings written by one must not be visible to
        the next, which is the property the old captured path destroyed."""
        with TempWiki():
            auth.update_settings({"api_mcp_key": "first"})
        with TempWiki():
            self.assertEqual(auth.get_settings(), {})


if __name__ == "__main__":
    unittest.main()
