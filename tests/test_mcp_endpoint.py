"""`/mcp` — the MCP endpoint a REMOTE client connects to.

**`mcp_server.py` was built for the wrong transport.** It is a stdio server: a process an
MCP client launches on the machine the client runs on, which needs a Python interpreter, a
checkout and a key file sitting beside the client. Reported as *"Im using claude in apps
on my phone and windows. so like i have no server... There's no filesystem access
anywhere in this program. I don't understand what you've done."* — all three sentences
correct. An account-level connector is the opposite arrangement: Anthropic's backend
connects OUT to an HTTPS URL from infrastructure that will never run this repo, so there
is no machine to put a file on and a phone is not one.

The transport was the only thing wrong, which is why this is a small change: `/api/mcp/*`
already does the work, the key tiers already exist, and the JSON-RPC dispatch was already
written without reference to stdout. `/mcp` is the HTTPS mouth on the same body.

What this module pins, and why each one:

  * **One dispatch for two transports.** `mcp_server.handle_message` decides what every
    method does for both, so they cannot drift about which tools exist or what a refusal
    looks like — this project's most-repeated bug, and the reason the stdio `handle()` is
    now a four-line wrapper around it.
  * **The loopback client duck-types `mcp_server.Client`**, so `call_tool`'s argument
    marshalling is reused rather than copied. A second copy of "which route does each tool
    hit" is the one copy least worth having.
  * **The tier is enforced by the ROUTE, not by this endpoint.** The bearer decides which
    key is forwarded and therefore which tools are advertised; presenting the write key
    and asking for a merge is refused by the curate route itself. That is what makes a
    single URL safe.
  * **Auth fails closed**, 401 carries `WWW-Authenticate`, and the key comparison is
    constant-time.

Shapes taken from a known-working deployment of the same design rather than from
documentation: stateless, one JSON-RPC message per POST, plain JSON back, no SSE stream,
no session id, static bearer, and tools the credential cannot use hidden from
`tools/list`.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import TempWiki

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import agent
import mcp_server

WRITE_KEY = "write-key-aaaa"
CURATE_KEY = "curate-key-bbbb"


class _Base(unittest.TestCase):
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
                    body="# Acme\n\n## Overview\n\nAcme makes anvils.\n")
        agent._title_map_cache = None
        # **Patched rather than written.** `update_settings` would put these in the
        # repository's REAL wiki/.user.json: auth.py computes its paths at import from its
        # own location and nothing rebinds them, so a settings write escapes TempWiki
        # entirely. Patching the seam the route actually reads keeps the test isolated —
        # and the harness caught the other way round, which is what it is for.
        self._keys = {"mcp_key": WRITE_KEY, "curate_key": CURATE_KEY}
        self._patch = mock.patch.object(
            serve, "_api_key", side_effect=lambda name="push_key": self._keys.get(name, ""))
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.serve.WIKI_DIR, self.serve.RAW_DIR, self.serve.REPO_ROOT = self._saved
        self.w.__exit__(None, None, None)

    def rpc(self, body, key=WRITE_KEY, raw=False):
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        r = self.c.post("/mcp", json=body, headers=headers)
        return r if raw else (r.status_code, r.get_json() if r.data else None)

    def call(self, name, args, key=WRITE_KEY):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                             "params": {"name": name, "arguments": args}}, key=key)
        self.assertEqual(st, 200)
        res = body["result"]
        return res["content"][0]["text"], bool(res.get("isError"))


class AuthTest(_Base):
    def test_no_credential_is_401_with_a_challenge(self):
        r = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"}, key=None, raw=True)
        self.assertEqual(r.status_code, 401)
        # A client told only "no" cannot know to retry with a bearer it already holds.
        self.assertIn("Bearer", r.headers.get("WWW-Authenticate", ""))

    def test_a_wrong_key_is_403(self):
        self.assertEqual(self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                  key="nope")[0], 403)

    def test_it_fails_closed_when_no_key_is_configured(self):
        """`"" == ""` must never authenticate everyone — the rule `_api_auth` carries."""
        self._keys = {}
        st, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"}, key="")
        self.assertEqual(st, 501)
        self.assertEqual(body["code"], "NOT_CONFIGURED")

    def test_the_key_comparison_is_constant_time(self):
        with mock.patch.object(self.serve.hmac, "compare_digest",
                               wraps=self.serve.hmac.compare_digest) as spy:
            self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertTrue(spy.called, "a plain != leaks the key to anyone timing the reply")


class ProtocolTest(_Base):
    def test_initialize_echoes_a_version_it_supports(self):
        for want in mcp_server.SUPPORTED_PROTOCOL_VERSIONS:
            with self.subTest(want=want):
                st, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": want}})
                self.assertEqual(st, 200)
                self.assertEqual(body["result"]["protocolVersion"], want)

    def test_an_unknown_version_gets_ours_rather_than_an_echo(self):
        """Reflecting an arbitrary string claims support for a wire shape nobody read."""
        st, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2099-01-01"}})
        self.assertEqual(body["result"]["protocolVersion"],
                         mcp_server.PROTOCOL_VERSION)

    def test_the_newest_supported_version_is_the_default(self):
        self.assertEqual(mcp_server.PROTOCOL_VERSION,
                         mcp_server.SUPPORTED_PROTOCOL_VERSIONS[0])

    def test_a_notification_gets_no_reply(self):
        """Answering one is a protocol error some clients treat as fatal, and
        notifications/initialized is the first thing every client sends."""
        r = self.rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, raw=True)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.data, b"")

    def test_an_unknown_method_is_a_jsonrpc_error(self):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 5, "method": "bogus"})
        self.assertEqual(body["error"]["code"], -32601)

    def test_a_malformed_body_is_refused_not_crashed(self):
        for bad in ("not a dict", 7, [], [1, 2]):
            with self.subTest(bad=bad):
                r = self.c.post("/mcp", json=bad,
                                headers={"Authorization": f"Bearer {WRITE_KEY}"})
                self.assertEqual(r.status_code, 400)

    def test_a_batch_answers_a_list(self):
        st, body = self.rpc([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                             {"jsonrpc": "2.0", "id": 2, "method": "ping"}])
        self.assertEqual(st, 200)
        self.assertEqual([m["id"] for m in body], [1, 2])

    def test_a_batch_of_only_notifications_answers_202(self):
        r = self.rpc([{"jsonrpc": "2.0", "method": "notifications/initialized"}], raw=True)
        self.assertEqual(r.status_code, 202)

    def test_GET_is_405_rather_than_a_parked_thread(self):
        """The spec permits 405 for a server with no standalone stream, and holding an SSE
        stream open would park a thread of the server that renders the wiki."""
        r = self.c.get("/mcp", headers={"Authorization": f"Bearer {WRITE_KEY}"})
        self.assertEqual(r.status_code, 405)


class TierTest(_Base):
    WRITE_TIER = {"read_page", "search_wiki", "page_report", "replace_passage",
                  "write_page"}
    CURATE_ONLY = {"find_duplicate_pages", "merge_pages", "rename_page"}

    def _tools(self, key):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, key=key)
        self.assertEqual(st, 200)
        return {t["name"] for t in body["result"]["tools"]}

    def test_the_write_key_is_not_offered_the_curation_tools(self):
        """A tool that always answers 403 costs the model a call and names no move."""
        got = self._tools(WRITE_KEY)
        self.assertEqual(got, self.WRITE_TIER)
        self.assertFalse(got & self.CURATE_ONLY)

    def test_the_curate_key_is_offered_both(self):
        self.assertEqual(self._tools(CURATE_KEY), self.WRITE_TIER | self.CURATE_ONLY)

    def test_the_ingest_agents_own_tools_are_never_exposed(self):
        """create_file/done/add_timeline_entry belong to an ingest folding in a source."""
        for name in ("create_file", "done", "add_timeline_entry", "update_section"):
            self.assertNotIn(name, self._tools(CURATE_KEY))

    def test_the_tier_is_enforced_by_the_ROUTE_not_by_this_endpoint(self):
        """The whole safety argument for one URL.

        `tools/list` hiding a tool is a courtesy; the refusal has to come from the route,
        or a client that calls a tool it was not offered would succeed.
        """
        text, is_error = self.call("merge_pages",
                                   {"loser": "wiki/entities/acme.md",
                                    "survivor": "wiki/entities/acme.md"},
                                   key=WRITE_KEY)
        self.assertTrue(is_error)
        self.assertIn("Invalid API key", text)

    def test_tools_list_matches_the_stdio_servers_own_answer(self):
        """Two transports, one catalogue. A divergence here is the drift this exists to
        prevent, and it would show up as a tool working in one client and missing in the
        other."""
        class _Stub:
            curate_key = CURATE_KEY
        self.assertEqual(self._tools(CURATE_KEY),
                         {t["name"] for t in mcp_server.tools_for(_Stub())})


class KeyHierarchyTest(_Base):
    """The curation key is a strict SUPERSET of the write key, and that must be real.

    Asked *"how do i add both keys, or is it dumb that you made 2 keys for levels?"* — and
    the first half has a hard answer: you cannot add both, because a connector carries one
    header. So the advice is "present the curation key and you get everything", which only
    holds if the write routes accept it.

    **They did not.** With only the curation key generated, `tools/list` advertised all
    eight tools and the five write-tier ones answered `501 NOT_CONFIGURED` for ever, since
    `/api/mcp/write` and its siblings check `mcp_key` by name. A tool that always refuses
    costs the model a call and names no move it can make — the rule this project already
    had — and it sat on the most likely path a reader of that advice takes.
    """

    def _read(self, key):
        return self.c.get("/api/mcp/read", query_string={"path": "wiki/entities/acme.md"},
                          headers={"Authorization": f"Bearer {key}"}).status_code

    def _rename(self, key):
        return self.c.post("/api/mcp/curate/rename", json={"path": "x", "new_path": "y"},
                           headers={"Authorization": f"Bearer {key}"}).status_code

    def test_the_curation_key_reaches_the_write_tier(self):
        self.assertEqual(self._read(CURATE_KEY), 200)

    def test_it_reaches_the_write_tier_even_as_the_only_key_configured(self):
        """The reported shape: generate just the curation key and use it."""
        self._keys = {"curate_key": CURATE_KEY}
        self.assertEqual(self._read(CURATE_KEY), 200)
        st, body = self.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "read_page",
                                        "arguments": {"path": "wiki/entities/acme.md"}}},
                            key=CURATE_KEY)
        self.assertFalse(body["result"].get("isError"),
                         "every advertised tool must be one the key can actually use")

    def test_the_write_key_does_NOT_reach_curation(self):
        """The hierarchy goes one way. This is the whole reason the second key exists:
        revoking the ability to delete pages without revoking paragraph edits."""
        self.assertEqual(self._rename(WRITE_KEY), 403)

    def test_the_push_key_is_not_widened_by_any_of_this(self):
        """It rides on a phone and in a bookmark and can only add a reading-list item."""
        self._keys = {"mcp_key": WRITE_KEY, "curate_key": CURATE_KEY, "push_key": "phone"}
        self.assertEqual(self._read("phone"), 403)
        self.assertEqual(self._rename("phone"), 403)

    def test_the_mcp_keys_do_not_reach_the_push_route(self):
        """Separate secrets in both directions, or revoking one depends on the other."""
        self._keys = {"mcp_key": WRITE_KEY, "curate_key": CURATE_KEY, "push_key": "phone"}
        for key in (WRITE_KEY, CURATE_KEY):
            with self.subTest(key=key):
                r = self.c.post("/api/push", json={"url": "https://example.com/a"},
                                headers={"Authorization": f"Bearer {key}"})
                self.assertEqual(r.status_code, 403)

    def test_it_still_fails_closed_when_the_whole_set_is_empty(self):
        self._keys = {}
        self.assertEqual(self._read(WRITE_KEY), 501)

    def test_push_key_is_deliberately_absent_from_the_superset_map(self):
        self.assertNotIn("push_key", self.serve._KEY_SUPERSETS)
        self.assertEqual(self.serve._KEY_SUPERSETS["mcp_key"], ("mcp_key", "curate_key"))


class ToolCallTest(_Base):
    def test_read_page_goes_through_the_real_route(self):
        text, is_error = self.call("read_page", {"path": "wiki/entities/acme.md"})
        self.assertFalse(is_error, text)
        self.assertIn("Acme makes anvils", text)

    def test_a_refusal_comes_back_as_a_RESULT_the_model_can_act_on(self):
        """isError, not a JSON-RPC error: every guard here names the call that works, and
        a transport-level error hides that text from the model."""
        st, body = self.rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "read_page",
                                        "arguments": {"path": "raw/escape.md"}}})
        self.assertEqual(st, 200, "a refused tool call is still a successful HTTP reply")
        self.assertTrue(body["result"]["isError"])
        # Not a grep for the word "error" — that is the trap this project keeps paying
        # for. The property is that the ROUTE's own refusal reaches the model intact, and
        # that refusal names the call that works (principle 4).
        text = body["result"]["content"][0]["text"]
        self.assertIn("wiki-relative", text)
        self.assertIn("wiki/entities/", text)

    def test_an_unknown_tool_is_reported_not_raised(self):
        text, is_error = self.call("no_such_tool", {})
        self.assertTrue(is_error)
        self.assertIn("unknown tool", text)

    def test_an_immutable_page_is_still_refused_over_the_connector(self):
        """The guards are the routes', so the transport cannot loosen them."""
        self.w.page("sources/x-2026-y.md", title="X 2026 Y", type="source",
                    body="# X 2026 Y\n\n## Summary\n\nText.\n")
        text, is_error = self.call("write_page",
                                   {"path": "wiki/sources/x-2026-y.md",
                                    "content": "---\ntitle: \"X\"\n---\n\n# X\n\nNew.\n"})
        self.assertTrue(is_error)
        self.assertIn("source page", text.lower())


class SharedImplementationTest(_Base):
    def test_the_loopback_client_duck_types_the_real_one(self):
        """`call_tool` is handed this object. A method the real client has and this one
        lacks is an AttributeError in the middle of somebody's edit."""
        # The PUBLIC surface plus `_key_for`, which decides which key a route is given
        # and is therefore part of the contract. `_send` is the real client's own
        # transport — the one thing this class exists to replace — so requiring it would
        # be asserting that the replacement reimplements what it replaced.
        needed = {n for n in dir(mcp_server.Client) if not n.startswith("_")}
        needed.add("_key_for")
        got = set(dir(self.serve._McpLoopbackClient))
        self.assertTrue(needed <= got, f"missing: {sorted(needed - got)}")
        self.assertNotIn("_send", {n for n in dir(self.serve._McpLoopbackClient)},
                         "the loopback client should not carry a network transport")

    def test_the_endpoint_uses_the_shared_dispatch(self):
        with mock.patch.object(mcp_server, "handle_message",
                               wraps=mcp_server.handle_message) as spy:
            self.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertTrue(spy.called,
                        "a second dispatch is how the two transports come to disagree")

    def test_the_stdio_wrapper_still_writes_its_reply(self):
        """`handle()` returning instead of printing would break every stdio client
        silently — the refactor that let the two share a dispatch has to keep that half."""
        import io
        out = io.StringIO()
        with mock.patch.object(mcp_server.sys, "stdout", out):
            mcp_server.handle(mock.Mock(curate_key=""),
                              {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertIn('"id": 1', out.getvalue())

    def test_the_budget_defaults_to_the_clients_own_constant(self):
        c = self.serve._McpLoopbackClient(key=WRITE_KEY)
        self.assertEqual(c.budget, mcp_server.DEFAULT_BUDGET_TOKENS)

    def test_the_stale_fallback_budget_is_not_the_old_false_claim(self):
        """200,000 tokens declares ~800,000 characters in one response, which no model
        emits, and four guards scale off it."""
        with mock.patch.object(self.serve, "_mcp_module", side_effect=ImportError):
            self.assertEqual(self.serve.mcp_server_default_budget(), 64_000)


if __name__ == "__main__":
    unittest.main()
