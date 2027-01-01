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
import logging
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
    # cite_sources and which_source are read/write-tier: which_source is read-only,
    # and cite_sources touches one page and is revertable from its own history.
    WRITE_TIER = {"read_page", "search_wiki", "page_report", "replace_passage",
                  "cite_sources", "clear_utility_tag", "which_source",
                  "write_page"}
    # create_page joined the curate tier so an oversized page can be SPLIT: write_page
    # only replaces a page that exists. It is curate rather than write because a
    # create is the one write here that page history cannot undo.
    # set_page_fields is curate by the same test: each write is revertable from the
    # page's own history, but none of them is confined to that page — an alias enters
    # the title map, so from the next relink every page naming it links HERE.
    CURATE_ONLY = {"find_duplicate_pages", "merge_pages", "rename_page", "create_page",
                   "set_page_fields"}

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

    def _instructions(self, key):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 9, "method": "initialize",
                             "params": {"protocolVersion": "2025-06-18"}}, key=key)
        self.assertEqual(st, 200)
        return body["result"].get("instructions", "")

    def test_the_orientation_tier_matches_the_TOOL_tier_through_the_real_route(self):
        """`test_mcp_instructions` pins `instructions_for` against a stub; this pins the
        half that decides which tier a bearer gets, which is `_mcp_remote_auth`.

        Telling a write-key client about merge_pages is `tools_for`'s own failure in the
        prologue: it would spend a call discovering a tool it was never offered.
        """
        write, curate = self._instructions(WRITE_KEY), self._instructions(CURATE_KEY)
        self.assertNotIn("merge_pages", write)
        self.assertIn("merge_pages", curate)
        # The curate tier gets everything the write tier gets, plus the curation block.
        #
        # This used to be `assertIn(write.strip(), curate)` — a literal containment that
        # held while the curate prologue was the write one with text appended. The version
        # stamp is deliberately PER TIER (it names how many tools this credential is
        # offered, 8 against 12), so the two now differ in their first line and containment
        # is false while the property it stood for is intact. **The letter changed; the
        # intent did not** — so the shared prose is what is compared, which is what the
        # assertion was always reaching for.
        self.assertIn(mcp_server.INSTRUCTIONS.strip(), write)
        self.assertIn(mcp_server.INSTRUCTIONS.strip(), curate)
        self.assertIn(mcp_server.CURATE_INSTRUCTIONS.strip(), curate)
        self.assertNotIn(mcp_server.CURATE_INSTRUCTIONS.strip(), write)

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


class LogLineTest(_Base):
    """What the MCP log line says, because it is the only record of a connector's work.

    An ingest's tool calls stream to the chat page and are saved to a transcript; nothing
    anywhere recorded an MCP client's. The first version of this line logged the METHOD —
    so every interesting entry read `MCP call: tools/call`, which says a request arrived
    and nothing about what it wanted. Asked *"Can the mcp log line include some info on
    the request?"*

    The line is also the only instrument for "I added the connector and it did not work":
    a line means Claude reached Lobotomy and shows what it sent, and silence means the
    request never arrived — which points at the proxy rather than at Flask. That is this
    project's own rule that an empty log is only evidence if every arriving request would
    have logged.
    """

    def setUp(self):
        super().setUp()
        self.lines = []
        outer = self

        class _Spy(logging.Handler):
            def emit(self, record):
                msg = record.getMessage()
                if msg.startswith("MCP "):
                    outer.lines.append(msg)

        self._h = _Spy()
        self.serve.log.addHandler(self._h)
        self.addCleanup(self.serve.log.removeHandler, self._h)

    def _line(self, body, key=CURATE_KEY):
        self.lines.clear()
        self.rpc(body, key=key)
        self.assertEqual(len(self.lines), 1, f"expected one line, got {self.lines}")
        return self.lines[0]

    def _call_line(self, name, args, key=CURATE_KEY):
        return self._line({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": args}}, key=key)

    def test_a_tool_call_names_the_tool_and_the_page(self):
        line = self._call_line("read_page", {"path": "wiki/entities/acme.md"})
        self.assertIn("read_page", line)
        self.assertIn("wiki/entities/acme.md", line)
        # Labelled by the TOOL, not by the method: "tools/call" is the same four words on
        # every interesting line in the file.
        self.assertNotIn("tools/call", line)

    def test_the_section_is_named_when_there_is_one(self):
        line = self._call_line("read_page", {"path": "wiki/entities/acme.md",
                                             "section": "Overview"})
        self.assertIn("§ Overview", line)

    def test_a_destination_reads_as_a_destination(self):
        line = self._call_line("merge_pages", {"loser": "wiki/entities/acme.md",
                                               "survivor": "wiki/entities/acme.md",
                                               "dry_run": True})
        self.assertIn("-> wiki/entities/acme.md", line)
        self.assertIn("dry_run=True", line)

    def test_PAGE_CONTENT_NEVER_REACHES_THE_LOG(self):
        """The one that matters. `content` is a whole page and `old_text`/`new_text` are
        passages; logging them puts the thing being written into a file that is read,
        grepped and pasted into bug reports — and this project has already filled a disk
        with its own log volume once. The SIZE is the useful half anyway: it is what
        `_truncation_refusal` reasons about."""
        secret = "ZZZ-UNIQUE-BODY-TEXT-ZZZ"
        body = f'---\ntitle: "Acme"\n---\n\n# Acme\n\n## Overview\n\n{secret}\n'
        line = self._call_line("write_page", {"path": "wiki/entities/acme.md",
                                              "content": body})
        self.assertNotIn(secret, line)
        self.assertIn(f"content {len(body):,} chars", line)

        line = self._call_line("replace_passage", {"path": "wiki/entities/acme.md",
                                                   "old_text": secret,
                                                   "new_text": secret + "!"})
        self.assertNotIn(secret, line)
        self.assertIn("old_text", line)
        self.assertIn("new_text", line)

    def test_an_unknown_argument_is_not_logged_at_all(self):
        """Whitelisted rather than "everything except": a tool added later with a bulky or
        sensitive argument is unlabelled until somebody names it, instead of being dumped
        into the log by default."""
        line = self._call_line("read_page", {"path": "wiki/entities/acme.md",
                                             "surprise_field": "SHOULD-NOT-APPEAR"})
        self.assertNotIn("SHOULD-NOT-APPEAR", line)

    def test_the_outcome_is_read_from_the_BODY_not_the_status(self):
        """A refusal is a RESULT here, not a transport error, so "200 OK" is true of a
        refused call and useless. Every guard names the call that works, and which guard
        fired is the thing worth finding in the log."""
        line = self._call_line("read_page", {"path": "raw/escape.md"})
        self.assertIn("REFUSED", line)
        self.assertIn("wiki-relative", line)

    def test_a_route_level_refusal_is_visible_too(self):
        line = self._call_line("merge_pages", {"loser": "wiki/entities/acme.md",
                                               "survivor": "wiki/entities/acme.md"},
                               key=WRITE_KEY)
        self.assertIn("REFUSED", line)
        self.assertIn("Invalid API key", line)

    def test_a_successful_call_says_so_and_how_big_the_reply_was(self):
        line = self._call_line("read_page", {"path": "wiki/entities/acme.md"})
        self.assertRegex(line, r"\| ok, [\d,]+ chars \|")

    def test_every_line_carries_a_duration(self):
        self.assertRegex(self._call_line("read_page", {"path": "wiki/entities/acme.md"}),
                         r"\| \d+ms$")

    def test_tools_list_reports_how_many_it_offered(self):
        """Which is the one number that says whether the tier came out right."""
        self.assertIn("13 tools", self._line({"jsonrpc": "2.0", "id": 1,
                                             "method": "tools/list"}, key=CURATE_KEY))
        self.assertIn("8 tools", self._line({"jsonrpc": "2.0", "id": 1,
                                             "method": "tools/list"}, key=WRITE_KEY))

    def test_initialize_carries_the_transport_headers_and_others_do_not(self):
        """Protocol and Accept are the suspects when a connector cannot be added at all,
        and on every other line they are two values repeated for ever."""
        init = self._line({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18"}})
        self.assertIn("accept", init)
        self.assertIn("protocol 2025-06-18", init)
        self.assertNotIn("accept", self._call_line("read_page",
                                                   {"path": "wiki/entities/acme.md"}))

    def test_a_notification_is_logged_even_though_it_has_no_reply(self):
        """Otherwise the first thing every client sends is invisible, and "nothing in the
        log" would stop meaning "nothing arrived"."""
        line = self._line({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIn("notifications/initialized", line)

    def test_each_message_of_a_batch_gets_its_own_line(self):
        self.lines.clear()
        self.rpc([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                  {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        self.assertEqual(len(self.lines), 2)
        self.assertTrue(all("[batch]" in ln for ln in self.lines))

    def test_the_arrows_cannot_be_confused(self):
        """`merge_pages a.md -> b.md -> ok` invites reading b.md as the outcome, which is
        why the outcome is pipe-separated."""
        line = self._call_line("merge_pages", {"loser": "wiki/entities/acme.md",
                                               "survivor": "wiki/entities/acme.md",
                                               "dry_run": True})
        self.assertEqual(line.count("|"), 2, line)

    def test_a_label_failure_never_fails_the_request(self):
        """Logging a call must not be more dangerous than not logging it."""
        with mock.patch.object(mcp_server, "call_preview",
                               side_effect=RuntimeError("boom")):
            st, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "read_page",
                                            "arguments": {"path": "wiki/entities/acme.md"}}})
        self.assertEqual(st, 200)
        self.assertFalse(body["result"].get("isError"), body)


class CallPreviewTest(unittest.TestCase):
    """`call_preview` lives beside the tool catalogue, so a tool whose arguments change is
    edited next to the thing that describes them. `agent.tool_arg_preview` is the same
    idea for the AGENT's tools and is deliberately not reused: only `search_wiki` is in
    both tables, so it would have labelled one tool of eight and fallen through for the
    rest — which looks like it works."""

    def test_it_is_bounded(self):
        long = "wiki/entities/" + ("x" * 500) + ".md"
        out = mcp_server.call_preview("read_page", {"path": long})
        self.assertLessEqual(len(out), 160)
        self.assertTrue(out.endswith("…"))

    def test_no_arguments_is_just_the_name(self):
        self.assertEqual(mcp_server.call_preview("find_duplicate_pages", {}),
                         "find_duplicate_pages")

    def test_a_false_flag_is_not_worth_a_word(self):
        self.assertNotIn("dry_run", mcp_server.call_preview(
            "merge_pages", {"loser": "a.md", "survivor": "b.md", "dry_run": False}))

    def test_every_sized_argument_is_a_size_and_never_text(self):
        for field in mcp_server._SIZED_ARGS:
            with self.subTest(field=field):
                out = mcp_server.call_preview("write_page", {field: "SECRET" * 40})
                self.assertNotIn("SECRET", out)
                self.assertIn("240 chars", out)

    def test_every_tool_in_the_catalogue_gets_a_label(self):
        """A tool whose arguments are all unlabelled still names itself, so a line can
        never be blank — and this is what notices a tool added without a preview arg."""
        for t in mcp_server.TOOLS + mcp_server.CURATE_TOOLS:
            with self.subTest(tool=t["name"]):
                self.assertTrue(mcp_server.call_preview(t["name"], {}).startswith(t["name"]))


class ServerDiscoverTest(_Base):
    """`server/discover` — the stateless replacement for the `initialize` handshake.

    Observed in the live log as `JSON-RPC error -32601: method not found: server/discover`:
    a connector probing for the method, falling back cleanly, and telling us we were a
    protocol era behind. Added in revision 2026-07-28 (SEP-2575); servers MUST implement it.

    The spec was READ rather than inferred, because this file already records what guessing
    at this wire protocol cost once — the server was built for the wrong transport entirely.
    Two fields a reasonable guess gets wrong are pinned here.
    """

    def _result(self, key=None):
        st, body = self.rpc({"jsonrpc": "2.0", "id": "discover-1",
                             "method": "server/discover"},
                            key=key or CURATE_KEY)
        self.assertEqual(st, 200, body)
        self.assertNotIn("error", body, body)
        return body["result"]

    def test_it_is_answered_rather_than_refused(self):
        self.assertEqual(self._result()["resultType"], "complete")

    def test_identity_lives_in_meta_not_at_the_top_level(self):
        """THE field a guess gets wrong: `initialize` has a top-level `serverInfo`, and
        discover puts it under a namespaced `_meta` key instead."""
        r = self._result()
        self.assertNotIn("serverInfo", r)
        self.assertEqual(r["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "lobotomy")

    def test_it_reports_the_versions_we_actually_serve(self):
        """**Not** the revision that introduced the method. Claiming 2026-07-28 would claim
        the whole modern era — per-request `_meta`, a validated `MCP-Protocol-Version`
        header, -32020, -32022, 404 for unknown methods — none of which is implemented. The
        honest answer is one a modern client can act on: it learns we are legacy-era and
        uses `initialize`, which is what it already does successfully."""
        r = self._result()
        self.assertEqual(r["supportedVersions"], list(mcp_server.SUPPORTED_PROTOCOL_VERSIONS))
        self.assertNotIn("2026-07-28", r["supportedVersions"])

    def test_the_caching_hints_are_present_and_private(self):
        """Mandatory on a `resultType: "complete"` result. `private` where the spec's own
        example says `public`, because this answer is scoped to the presented CREDENTIAL —
        a curate key is told about merge_pages and a write key is not, so a shared cache
        could serve one client's advertisement to another."""
        r = self._result()
        self.assertEqual(r["cacheScope"], "private")
        self.assertEqual(r["ttlMs"], 0)

    def test_the_advertisement_is_tier_scoped_like_tools_list(self):
        """Which is also why it must not be cached across credentials."""
        self.assertNotEqual(self._result(CURATE_KEY)["instructions"],
                            self._result(WRITE_KEY)["instructions"])

    def test_params_may_be_omitted(self):
        """The spec does not say whether `params` is required for discover, so accepting
        its absence is the permissive reading — and a client that sends none must not get
        a crash."""
        st, body = self.rpc({"jsonrpc": "2.0", "id": 9, "method": "server/discover"},
                            key=CURATE_KEY)
        self.assertEqual(st, 200, body)
        self.assertIn("result", body)

    def test_an_unknown_method_is_still_refused(self):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 3, "method": "server/invented"},
                            key=CURATE_KEY)
        self.assertEqual(body["error"]["code"], -32601)


class VersionHandshakeTest(_Base):
    """The handshake names the code that is answering.

    `serverInfo.version` was hardcoded "1" for months, so the protocol's own identity slot
    said nothing. Asked *"is there a version mcp call so you can confirm we're all speaking
    the same language?"* after a session spent establishing that the server advertised 11
    tools while two separate clients listed the pre-deploy 8 — a question nothing reachable
    from inside a client could answer.
    """

    def test_initialize_reports_the_deployed_version(self):
        st, body = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2025-06-18"}}, key=CURATE_KEY)
        self.assertEqual(st, 200, body)
        got = body["result"]["serverInfo"]["version"]
        self.assertNotEqual(got, "1", "serverInfo.version is still the hardcoded placeholder")
        self.assertEqual(got, self.serve.deployed_version_cached())

    def test_discover_reports_it_too(self):
        """Both doors, always — a client using one era must not learn less than the other."""
        st, body = self.rpc({"jsonrpc": "2.0", "id": 2, "method": "server/discover"},
                            key=CURATE_KEY)
        meta = body["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]
        self.assertEqual(meta["version"], self.serve.deployed_version_cached())

    def test_the_instructions_carry_the_version_and_the_tool_count(self):
        """**The only part of the handshake a model reliably sees.** A client shows
        `instructions`; it does not generally show `serverInfo`. This is what turns the
        stale-catalogue question from an hour into one step."""
        st, body = self.rpc({"jsonrpc": "2.0", "id": 3, "method": "initialize",
                             "params": {}}, key=CURATE_KEY)
        instr = body["result"]["instructions"]
        self.assertIn(self.serve.deployed_version_cached(), instr)
        self.assertIn("13 tools", instr)

    def test_the_count_in_the_stamp_matches_what_is_advertised(self):
        """Two numbers from one handshake that disagreed would be worse than neither."""
        for key, n in ((CURATE_KEY, 13), (WRITE_KEY, 8)):
            with self.subTest(key=key):
                _, init = self.rpc({"jsonrpc": "2.0", "id": 4, "method": "initialize",
                                    "params": {}}, key=key)
                _, lst = self.rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/list"}, key=key)
                self.assertEqual(len(lst["result"]["tools"]), n)
                self.assertIn(f"{n} tools", init["result"]["instructions"])

    def test_a_client_that_does_not_know_says_unknown(self):
        """A stdio client launched on somebody's laptop legitimately cannot know which code
        the server is running, so "unknown" is a real answer and not a crash."""
        class Bare:
            curate_key = ""
        self.assertEqual(mcp_server.server_version(Bare()), "unknown")
        self.assertIn("unknown", mcp_server.version_stamp(Bare()))

    def test_the_version_is_not_recomputed_per_request(self):
        """`deployed_version()` shells out to `git log` with a 5s timeout when there is no
        .version file, so it must never sit on a request path."""
        calls = []
        real = self.serve.deployed_version
        self.serve._DEPLOYED_VERSION = None
        self.serve.deployed_version = lambda: (calls.append(1), real())[1]
        try:
            for i in range(4):
                self.rpc({"jsonrpc": "2.0", "id": i, "method": "initialize",
                          "params": {}}, key=CURATE_KEY)
            self.assertEqual(len(calls), 1, f"computed {len(calls)} times, want once")
        finally:
            self.serve.deployed_version = real
