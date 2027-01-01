#!/usr/bin/env python3
"""MCP server for Lobotomy — put an LLM's judgement where the report-only tools stop.

Asked for as *"I made a mcp for another app. How about mcp for lobotomy? Then I can get
you to rewrite pages..."*, and it lands on a gap this project has written down six times.
Every mechanical report here ends the same way — `overview_drift.py`, `page_report.py`,
`bleeding_titles.py`, the RATCHET check — with no `--apply`, because *"every repair here
is a judgement about what the page is for"*. A machine can FIND those; only judgement
fixes them. This is the pipe that puts judgement on the other end.

TWO DESIGN DECISIONS, BOTH LOAD-BEARING
---------------------------------------

**1. It is an HTTP client of the running server, never a second process editing `wiki/`.**
CLAUDE.md records that splitting the ingest into its own process was deferred for one
specific reason: it *"turns a single-writer wiki into a two-writer one, which is exactly
what the autolinker's cache invalidation assumes is not true — the mtime backstop would
become load-bearing rather than a backstop"*. An MCP server with filesystem access is that
same second writer, arriving through a different door. Going through `/api/mcp/*` keeps
serve.py the only writer, and every read and edit inherits `_atomic_write`, the history
snapshot, the autolink, the write-path guards and the ownership inheritance for free.

It is also the only design that reaches the data: the wiki lives on the jail and the
client does not, so a filesystem MCP server would read an empty tree.

**2. The write guards stay ON.** All of them — read-before-write, the heading rules,
summary accretion, the shrink refusal, `wiki/sources/` immutability, `raw/` untouchable.
An MCP client is an LLM editing the wiki, which is the exact condition those guards exist
for; turning them off for the client that seems clever enough not to need them is how the
invariants rot, and this project has receipts on that. `allow_shrink=true` is already the
designed opt-out for consolidation, which is what "rewrite pages" mostly means.

WHAT THE BUDGET IS FOR
----------------------
Four guards derive their threshold from the caller's output budget, and all four used to
read `cfg_int("llm", "max_tokens")` — correct for the configured provider, wrong for this
client. A capable client was being refused a rewrite **it can actually perform**, and the
sections where that bites are precisely the RATCHET ones no agent tool can repair. So the
budget travels with the request (`--budget`, default below) and `agent.output_budget`
scopes it to that request. See `agent.output_budget_tokens`.

READ-BEFORE-WRITE NEEDS NO NEW MACHINERY, WHICH IS WORTH KNOWING
----------------------------------------------------------------
These calls are stateless, so read coverage recorded by one does not survive into the
next, and `update_section` will refuse a blind write. That is fine rather than a problem:
the refusal **hands the section back and credits coverage**, so a blind write costs one
extra round trip and then succeeds. Over MCP a round trip is milliseconds; the reason
those handbacks were built is that the same round costs ~60s at `max_rpm: 1`. Nothing has
to be invented, and no guard has to be weakened, to make this work.

WHICH TRANSPORT YOU WANT, AND WHY THIS IS PROBABLY NOT IT
----------------------------------------------------------
**This is a STDIO server: a process an MCP client launches on the machine the client runs
on.** It needs a Python interpreter, a checkout and a key file sitting beside that client,
which is the right shape for Claude Code or a desktop config and reachable from nothing
else. In particular it cannot serve an **account-level connector** — there, Anthropic's
backend connects OUT to an HTTPS URL from infrastructure that will never run this repo, so
there is no machine of yours in the picture and a phone is certainly not one.

For that, `serve.py` serves MCP itself at **`POST /mcp`**: add the URL as a custom
connector with "No sign-in" and an `Authorization: Bearer <mcp_key>` header, and nothing is
installed anywhere. `/settings` prints the exact URL and header.

Both transports run `handle_message` and `TOOLS` from this module, so neither can drift
about which tools exist or what a refusal says; `serve.py` reaches them through a loopback
client that duck-types `Client`.

USAGE
-----
    python3 tools/mcp_server.py                      # reads ~/.lobotomy/mcp.json

`/settings` on the server generates that file's contents for you to save. It holds the
base URL, the key and the budget, so the command line carries no secret and no arguments
at all — which is what an MCP client needs, since a client launches this process and
anything it must pass would have to live in the client's own config file instead.

**A file rather than an environment variable, and the reason is not the obvious one.** An
argument is visible in `ps`; an env var is not, but it is readable from
`/proc/<pid>/environ` by the same user, it is inherited by every child process, and — the
part that actually decides it — an MCP client sets it by writing it into the client's
JSON config. So "use the environment" does not avoid putting the secret in a file; it just
moves it to a file nothing here can check the permissions of. This one is checked.

`config.json` is read only as a fallback, for the case where this runs ON the server: it
is the same key, and `api.mcp_key` is already there.
"""
import argparse
import json
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: What this client can emit in ONE RESPONSE, in tokens — not its context window, and not
#: what it can produce across a conversation.
#:
#: **The first value here was 200,000 and that was a false claim.** Four server-side guards
#: scale off this number, so declaring a budget the client cannot actually emit teaches
#: them to approve a rewrite that will run out of room — and a rewrite that stops early is
#: exactly the silent condensation the shrink guards exist to catch. `update_file`'s guard
#: refuses a body cut over 40%, so a 223KB page truncated to 140KB (a 37% cut) would slip
#: UNDER it and reach disk.
#:
#: 64,000 is a current frontier model's single-response output ceiling, which makes the
#: 93,637-char section that motivated all this genuinely rewritable (half of 256,000 chars)
#: without claiming four times the headroom that exists. Lower it with --budget when
#: driving from a smaller model; the server clamps, it cannot verify.
DEFAULT_BUDGET_TOKENS = 64_000

#: Seconds. A read of a 200KB page across the public internet is not instant, and the
#: server may be mid-autolink; `agent`'s own guards make the work bounded, not fast.
HTTP_TIMEOUT = 120

#: Protocol revisions this server will speak, newest first. **A declared set rather than
#: echoing whatever the client asks for**: reflecting an arbitrary version claims support
#: for a wire shape nobody here has read, and answering only with our own refuses a newer
#: client that would have worked. `initialize` therefore returns the client's requested
#: version when it is one of these and the newest one otherwise, which is what the spec
#: asks for. Nothing in this server is version-sensitive in practice — it serves tools,
#: and `tools/list` and `tools/call` are unchanged across all three — so the list is a
#: statement about what has been checked, not a compatibility shim.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

#: Where the client's settings live by default. `/settings` prints exactly this file.
DEFAULT_KEY_FILE = "~/.lobotomy/mcp.json"

#: The `match` values the duplicate report emits, and the paging bounds the route applies.
#: **These are a declared COPY of `agent.DUPLICATE_MATCH_KINDS`, `_MCP_MAX_FINDINGS` and
#: `_MCP_MAX_DUPLICATE_GROUPS`**, not a shared definition — this module may not import
#: anything server-side (`NoSecondWriterTest` asserts it with AST), so the boundary that
#: keeps it from becoming a second writer also keeps it from reading the server's
#: constants. Two copies drift, so `tests/test_duplicate_paging.py` asserts they agree:
#: the numbers appear in a tool DESCRIPTION, which is the only documentation a connector
#: gets before its first call, so a stale one is a lie told to every client.
DUPLICATE_MATCH_KINDS = ("exact", "plural")
MAX_FINDINGS = 15
MAX_DUPLICATE_GROUPS = 60


class ConfigError(Exception):
    """The key file is missing, unreadable, malformed, or readable by other users."""


def load_client_config(path: str) -> dict:
    """Read `{base_url, mcp_key, budget}` from a JSON file, refusing a loose one.

    **The permission check is the whole reason a file beats an env var here**, so it is a
    refusal and not a warning: a key file that any other account on the box can read is
    strictly worse than the environment variable it replaced, and a warning on stderr goes
    to wherever the MCP client sends stderr, which is frequently nowhere. Owner-only or it
    does not load.

    Group and other are checked separately from the owner bits so the message can say
    which, and the fix it names is the one command that works.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        raise ConfigError(
            f"no key file at {p}. Open /settings on your Lobotomy server, generate an MCP "
            f"key, and save the block it gives you to that path:\n"
            f"  mkdir -p {p.parent} && chmod 700 {p.parent}\n"
            f"  <paste into {p}>\n"
            f"  chmod 600 {p}")
    try:
        mode = p.stat().st_mode
    except OSError as e:
        raise ConfigError(f"could not stat {p}: {e}") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(
            f"{p} is readable by other users (mode {stat.S_IMODE(mode):04o}) and holds an "
            f"API key for your whole wiki. Fix it with:\n  chmod 600 {p}")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"could not read {p}: {e}") from None
    except ValueError as e:
        raise ConfigError(f"{p} is not valid JSON: {e}") from None
    if not isinstance(cfg, dict):
        raise ConfigError(f"{p} should contain a JSON object, got {type(cfg).__name__}")
    return cfg


def load_server_config() -> dict:
    """`api.mcp_key` and `server.base_url` from the server's own `config.json`.

    Only useful when this runs ON the server, which is a real case and the one where
    asking the user to copy a key from one file on the box into another file on the same
    box would be ceremony. Absent or unreadable is not an error here — it is simply not
    this deployment, and `main` reports what it could not find rather than guessing.

    Note it reads the FILE and does not import `config.py`: that module calls `sys.exit()`
    at import when config.json is missing, which would turn "you are not on the server"
    into a dead process, and importing it would also make this module depend on the
    server side that `NoSecondWriterTest` asserts it does not.
    """
    p = Path(__file__).resolve().parent.parent / "config.json"
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    api = cfg.get("api") or {}
    server = cfg.get("server") or {}
    out = {}
    if isinstance(api, dict) and api.get("mcp_key"):
        out["mcp_key"] = str(api["mcp_key"]).strip()
    # Without this the documented "running beside the server" fallback silently dropped
    # the curation tier even with api.curate_key set -- and the symptom is three tools
    # simply not being offered, which reads as "not built yet" rather than as a bug.
    if isinstance(api, dict) and api.get("curate_key"):
        out["curate_key"] = str(api["curate_key"]).strip()
    if isinstance(server, dict) and server.get("base_url"):
        out["base_url"] = str(server["base_url"]).strip()
    return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """A refusal from the server, carried to the client as tool text rather than raised.

    A tool that throws gives the model a transport error; a tool that RETURNS the refusal
    gives it the thing the refusal says to do next. Every write-path guard here is written
    to name a call that works (principle 4), so losing that text to an exception would
    discard the most useful part of the reply.
    """


class Client:
    def __init__(self, base_url: str, key: str, budget: int = DEFAULT_BUDGET_TOKENS,
                 curate_key: str = ""):
        self.base = base_url.rstrip("/")
        self.key = key
        #: Optional, higher privilege: merge, rename, and the duplicate scan's siblings.
        #: Absent means those tools are not advertised at all, which is the honest shape —
        #: a tool that always answers 501 is worse than one that is not offered.
        self.curate_key = curate_key
        self.budget = budget

    def _key_for(self, route: str) -> str:
        """`curate_key` for the curation routes, the write key otherwise.

        Picked from the ROUTE rather than passed per call, so a new curation route cannot
        be added and accidentally authenticated with the lesser key."""
        if "/curate/" in route and self.curate_key:
            return self.curate_key
        return self.key

    def post(self, route: str, **body) -> dict:
        """A write. Same error handling as `get` — one `_request` does both, so a proxy's
        HTML 504 cannot be reported one way on a read and another on a write."""
        body.setdefault("budget", self.budget)
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}{route}", data=data, method="POST",
            headers={"Authorization": f"Bearer {self._key_for(route)}",
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "X-Requested-With": "XMLHttpRequest"})
        return self._send(req)

    def get(self, route: str, **params) -> dict:
        params.setdefault("budget", self.budget)
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        url = f"{self.base}{route}?{qs}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._key_for(route)}",
            "Accept": "application/json",
            # Three independent signals say "this is a fetch" to require_login, which
            # answers 401 JSON to one and a redirect to a navigation. Without this a
            # session-protected route would hand back the login page's HTML with status
            # 200 and json.loads would die on the "<" of "<!DOCTYPE" — the exact bug
            # CLAUDE.md records being reported three times.
            "X-Requested-With": "XMLHttpRequest",
        })
        return self._send(req)

    def _send(self, req) -> dict:
        """The one transport. Shared by `get` and `post` so a proxy's HTML 504 cannot be
        explained one way on a read and another on a write."""
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                raw = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except ValueError:
                # An HTML body did not come from Lobotomy: every route answers JSON and
                # `_unhandled` turns even a crash into JSON, so this is the proxy.
                raise ApiError(
                    f"HTTP {e.code} with a non-JSON body — the request did not reach "
                    f"Lobotomy itself. Check the reverse proxy's log. First 200 bytes: "
                    f"{raw[:200]!r}") from None
            raise ApiError(body.get("error") or f"HTTP {e.code}: {raw[:200]}") from None
        except urllib.error.URLError as e:
            raise ApiError(f"could not reach {self.base}: {e.reason}") from None
        try:
            return json.loads(raw)
        except ValueError:
            raise ApiError(f"server did not answer JSON: {raw[:200]!r}") from None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
#
# Read-only for now, deliberately. The writes are a separate, louder change and want their
# own review: this half is enough to ask the live wiki what is wrong with it, and it cannot
# damage anything.

TOOLS = [
    {
        "name": "read_page",
        "description": (
            "Read a wiki page, or one named section of it. Above the caller's read limit a "
            "whole page comes back as an OUTLINE (every section, its size, its opening "
            "characters) rather than text; pass offset=0 to page through it instead. A "
            "section longer than half the output budget also comes back as an outline of "
            "its blocks, because it cannot be rewritten in one response."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "wiki-relative, e.g. wiki/entities/donald-trump.md"},
                "section": {"type": "string",
                            "description": "optional section name, e.g. Overview"},
                "offset": {"type": "integer",
                           "description": "character offset for paging a large page; "
                                          "omit for the outline"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_wiki",
        "description": (
            "Full-text search across the wiki, best first. Keywords are AND-matched, "
            "case-insensitive, against each page's text. Filters, space-separated with "
            "the keywords: in:entities|concepts|sources|synthesis restricts to one "
            "subdirectory, tag:<value> requires a frontmatter tag (tag:_todo lists pages "
            "a merge left needing a summary rewrite), after:YYYY-MM-DD and "
            "before:YYYY-MM-DD bound the page's created date, and OR separates "
            "alternatives within a group ('tariff OR tariffs china' is (tariff|tariffs) "
            "AND china). A hit is a path, a title and a score — read_page is how you see "
            "any of the text."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "keywords plus optional in:/tag:/after:/before:"},
                "limit": {"type": "integer", "description": "1-100, default 20"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "page_report",
        "description": (
            "Everything mechanically wrong with one page, measured rather than read: empty "
            "sections, illegal or duplicate headings, summary drift, dumping grounds, "
            "duplicated paragraphs and bullets, dead and split links, competing link "
            "targets, source problems, and RATCHET — sections too long for any agent tool "
            "to consolidate, which can only be repaired by hand. Report-only; nothing is "
            "changed. These are the findings whose fix is a judgement, which is what this "
            "server is for."),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
]


WRITE_TOOLS = [
    {
        "name": "replace_passage",
        "description": (
            "Change part of a page: quote a passage exactly as it appears and give its "
            "replacement (empty string deletes it). THE TOOL TO PREFER — it is what a "
            "person does in an editor, which is not retyping the page to change a "
            "paragraph. A quote that matches nothing, or matches twice, is refused rather "
            "than guessed at, so it fails loudly instead of writing the wrong thing. "
            "Whitespace and wiki link markup are ignored when matching, so quote the prose "
            "as you read it."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "wiki-relative, e.g. wiki/entities/donald-trump.md"},
                "old_text": {"type": "string",
                             "description": "the passage, quoted from the page"},
                "new_text": {"type": "string",
                             "description": 'what replaces it; "" deletes it'},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "write_page",
        "description": (
            "Replace a WHOLE page, frontmatter and all — one write, like saving in the web "
            "editor. Use it only for a page you can emit completely: every byte you send "
            "is a byte you generate, so a large page costs its whole length in output and "
            "a rewrite cut off at your ceiling is refused. Prefer replace_passage. "
            "Refused on wiki/sources/ pages (a snapshot of a raw source), on log.md and "
            "index.md (generated, and not revertable), on a rewrite that ends mid-thought, "
            "and on one missing its frontmatter. A deliberate large cut needs "
            "acknowledge_shrink. Every write is revertable from the page's history."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string",
                            "description": "the complete new page, frontmatter first"},
                "acknowledge_shrink": {
                    "type": "boolean",
                    "description": "set when deliberately consolidating and the page gets "
                                   "much shorter; says the cut is intended"},
            },
            "required": ["path", "content"],
        },
    },
]


# which_source is read-only, so it is in the BASE tier: every key gets it.
TOOLS = TOOLS + [
    {
        "name": "cite_sources",
        "description": (
            "Add source pages to a page's sources: frontmatter WITHOUT re-emitting the "
            "page — one read and one write whatever the page's size, where write_page on "
            "a large page re-sends every character and can time out. Additive only: a "
            "source records what the page rests on, so removing one is a page edit. Takes "
            "a bare slug or a full wiki/sources/... path, either way. One naming no source "
            "page is refused rather than written, because a dead citation reads as "
            "provenance. Use which_source first; do not guess."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "the page to cite them on"},
                "sources": {"type": "array", "items": {"type": "string"},
                            "description": "source pages, as slugs or wiki/sources/... paths, e.g. from which_source"},
            },
            "required": ["path", "sources"],
        },
    },
    {
        "name": "set_utility_tag",
        "description": (
            "Add or remove a utility tag (one beginning '_', such as _todo) in a page's "
            "tags: frontmatter WITHOUT re-emitting the page — one read and one write "
            "whatever the page's size, so it works on a page too big to rewrite. Pass "
            "on=false (the default) to clear, on=true to set. Clearing is how a page a "
            "merge marked '_todo' is signed off once its summary has been rewritten; "
            "setting is how you mark a page to come back to. Subject tags cannot be "
            "changed here — one says what the page is about, so editing it is a page edit. "
            "Clearing is REFUSED while the '**TODO — merged from …**' marker is still in "
            "the body, because the tag is how the page is found: remove that line with "
            "replace_passage first. Setting has no such refusal — adding a tag cannot make "
            "a page unlistable."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "wiki-relative page path"},
                "tag": {"type": "string",
                        "description": "the utility tag; defaults to _todo"},
                "on": {"type": "boolean",
                       "description": "true to set the tag, false (default) to clear it"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "which_source",
        "description": (
            "Which source a passage on a page came from, for citing it on a page you have "
            "moved it to. Quote ONE sentence. Every answer says how it was reached: a "
            "permanent provenance record and revision blame are exact, while source-page "
            "candidates are a suggestion to confirm, not a finding. THREE answers mean "
            "nothing should be cited: 'unknown', 'pruned' (the page has been written to "
            "more often than the revision store keeps, so the write that introduced the "
            "passage is gone) and 'baselined' (the text predates the provenance record). "
            "Never guess a source into frontmatter. Blame the page the text was "
            "written ON, not one it was moved to: a curation write names no source."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "wiki-relative page the passage is on"},
                "passage": {"type": "string", "description": "one sentence, quoted from the page"},
            },
            "required": ["path", "passage"],
        },
    },
]

CURATE_TOOLS = [
    {
        "name": "create_page",
        "description": (
            "Create a page that does not exist yet, so detail can be moved OFF an "
            "oversized page and onto its own. write_page cannot do this — it refuses a "
            "path that is not already a file. Give the BODY as `content`: the "
            "frontmatter is written for you, and `type` comes from the directory, so "
            "the path must be under wiki/entities/, wiki/concepts/ or wiki/synthesis/. "
            "The filename must be a lowercase-hyphenated slug. Write plain prose and no "
            "markdown links — the autolinker adds them, and it runs on the new page "
            "immediately. Note that a create is the one write here that page history "
            "cannot undo: the page had no earlier version, so reversing it means "
            "merge_pages or rename_page."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "wiki-relative, e.g. wiki/entities/canada-trade-war.md"},
                "title": {"type": "string", "description": "the page's title: line and its H1"},
                "content": {"type": "string",
                            "description": "the body — '## Section' headings and prose, no frontmatter"},
            },
            "required": ["path", "title", "content"],
        },
    },
    {
        "name": "find_duplicate_pages",
        "description": (
            "Groups of pages whose titles normalise to the same subject — five spellings "
            "of one utility, a page created twice under different wording. Report only: a "
            "parent holding company and its operating subsidiary normalise alike and are "
            "correctly TWO pages, so this says 'these collide', never 'merge these'. "
            "Each group carries match: 'exact' for a normalised-title collision, 'plural' "
            "for the weaker singular/plural fold (Tariff/Tariffs). Exact groups sort "
            "first and biggest first, so on a large report every plural group is past the "
            "first page: pass match='plural' to reach them, or step offset. Start a "
            "cleanup here."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "match": {"type": "string", "enum": list(DUPLICATE_MATCH_KINDS),
                          "description": ("only groups found by this rule; omit for all. "
                                          "An unknown value is refused rather than "
                                          "ignored")},
                "offset": {"type": "integer",
                           "description": ("skip this many groups, for paging through a "
                                           "report longer than one page. The reply's "
                                           "groups_total counts the groups MATCHING the "
                                           "filter, which is what to page against")},
                "limit": {"type": "integer",
                          "description": (f"groups per page, default {MAX_FINDINGS}, "
                                          f"clamped to {MAX_DUPLICATE_GROUPS}")},
            },
        },
    },
    {
        "name": "merge_pages",
        "description": (
            "Fold one page into another and delete the loser. **dry_run defaults to TRUE** "
            "— a merge refuses while the loser still says anything the survivor does not, "
            "and that refusal, listing the lines, is the useful output. Pass carry=true to "
            "append those lines to the survivor's matching sections automatically; a "
            "carried SUMMARY is marked with a visible TODO and the _todo tag rather than "
            "folded silently. Destructive: the loser is deleted. Its final content is "
            "snapshotted to its own page history first, so it can still be read back."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loser": {"type": "string", "description": "the page to fold in and delete"},
                "survivor": {"type": "string", "description": "the page that remains"},
                "carry": {"type": "boolean",
                          "description": "append the loser's unmatched lines to the "
                                         "survivor instead of refusing"},
                "dry_run": {"type": "boolean",
                            "description": "default TRUE; pass false to actually merge"},
                "strict_summary": {"type": "boolean",
                                   "description": "refuse rather than carry a summary delta"},
            },
            "required": ["loser", "survivor"],
        },
    },
    {
        "name": "rename_page",
        "description": (
            "Rename a page: the file, its history, its title, and every inbound link "
            "across the whole wiki. Use it when a page's title is a common word or a "
            "fragment — a page titled 'United' turned 'United Nations' into a link to an "
            "airline everywhere. A link whose display text WAS the old title is stripped "
            "to plain text rather than repointed, because that text is what the rename "
            "declares wrong; run relink afterwards and the prose that genuinely names the "
            "subject links again. Moving between entities/ and concepts/ carries type: "
            "along. Try dry_run first: it reports how many pages would be touched."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "new_path": {"type": "string"},
                "new_title": {"type": "string",
                              "description": "set title: too — usually the actual point"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["path", "new_path"],
        },
    },
    {
        "name": "set_page_fields",
        "description": (
            "Set a page's aliases, no_autolink or deprecated flag WITHOUT rewriting the "
            "page: the body is never touched, so this costs the same on a 500KB page as "
            "on a small one and runs no link pass. aliases are extra names the autolinker "
            "should match for this page — use them when prose writes a subject a way the "
            "title does not ('2026 Midterms' for '2026 Midterm Elections'); an alias "
            "already belonging to another page is REFUSED, because one name pointing at "
            "two pages makes the winner a matter of spelling. no_autolink: true withdraws "
            "the page from linking while keeping it findable, which is the setting for a "
            "title that is also a common word ('Lost', 'Power') and bleeds onto ordinary "
            "prose. deprecated: true retires the page. Pass false to either flag to clear "
            "it. Existing aliases survive: pass remove_aliases to take one off. Pages "
            "written before the change keep the links they have until their next write or "
            "a whole-wiki relink."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "wiki-relative, e.g. wiki/entities/lost.md"},
                "add_aliases": {"type": "array", "items": {"type": "string"},
                                "description": "names to ADD; existing ones are kept"},
                "remove_aliases": {"type": "array", "items": {"type": "string"}},
                "no_autolink": {"type": "boolean"},
                "deprecated": {"type": "boolean"},
            },
            "required": ["path"],
        },
    },
]

TOOLS = TOOLS + WRITE_TOOLS


#: Arguments worth naming in a log line — the ones that say WHICH page or query a call was
#: about. Ordered, because dict order varies between calls and a preview that just took
#: the first value showed the path on some calls and the section on others:
#: `tool_arg_preview`'s own lesson, which is why `§` and `->` are positional here.
_PREVIEW_ARGS = ("path", "section", "query", "loser", "survivor", "new_path", "title", "new_title",
                 "passage", "sources",
                 "offset", "match", "limit", "tag", "add_aliases", "remove_aliases",
                 "no_autolink", "deprecated", "dry_run", "carry", "acknowledge_shrink")

#: Arguments reported as a SIZE and never as text. `content` is a whole page and
#: `old_text`/`new_text` are passages — logging them would put the thing being written
#: into a file that is read, grepped and pasted into bug reports, and this project has
#: already filled a disk with its own log volume once. The size is the useful half anyway:
#: it is what `_truncation_refusal` reasons about.
_SIZED_ARGS = ("content", "old_text", "new_text")


def call_preview(name: str, args: dict, limit: int = 160) -> str:
    """One line naming what a tool call asked for.

    **Lives here rather than in `serve.py` because this module owns the tool catalogue**,
    so a tool whose arguments change is edited next to the thing that describes them.
    `agent.tool_arg_preview` is the same idea for the AGENT's tools and is deliberately
    not reused: only `search_wiki` appears in both tables, so it would have labelled one
    tool of eight and fallen through for the rest — which looks like it works.

    Whitelisted rather than "everything except": a tool added later with a bulky or
    sensitive argument is then unlabelled until somebody names it, instead of being
    dumped into the log by default.
    """
    args = args or {}
    parts = []
    for k in _PREVIEW_ARGS:
        v = args.get(k)
        if v in (None, "", False):          # an absent flag is not worth a word
            continue
        if k in ("path", "query", "loser"):
            parts.append(str(v))            # the subject: bare, it needs no label
        elif k == "section":
            parts.append(f"§ {v}")
        elif k in ("survivor", "new_path"):
            parts.append(f"-> {v}")         # a destination reads as a destination
        else:
            parts.append(f"{k}={v}")
    for k in _SIZED_ARGS:
        v = args.get(k)
        if isinstance(v, str):
            parts.append(f"{k} {len(v):,} chars")
    out = " ".join([name] + parts) if parts else name
    return out if len(out) <= limit else out[:limit - 1] + "…"


#: Orientation returned from `initialize`, which is the protocol's own slot for it: a
#: client prepends it to its context once per session, before any tool is called.
#:
#: **The gap it closes is one CLAUDE.md states as a rule and this server broke.** The
#: ingest agent gets the whole of `LOBOTOMY.md` prepended on every round; a connector got
#: eight tool descriptions and learned every invariant by REFUSAL — *"a guard added in
#: code needs a matching line in LOBOTOMY.md. Discovering a rule by refusal costs a round;
#: reading it in the schema costs nothing."* Over MCP a round is milliseconds rather than
#: the ~60s it costs at `max_rpm: 1`, so this is cheaper rather than free — but a refused
#: write is still a composed page thrown away, and two of these rules (links, generated
#: sections) are ones a client would otherwise satisfy by writing something WRONG that
#: nothing refuses.
#:
#: **Deliberately short, and that is a cost decision rather than taste.** It is sent every
#: session whether or not it is needed, so it carries only what cannot be derived from the
#: tool list and what a client would otherwise get wrong silently. `LOBOTOMY.md` is 56KB
#: and is the ingest agent's schema, not this: a curation client is editing pages that
#: exist, not deciding how to fold in a source.
INSTRUCTIONS = """\
Lobotomy is a personal knowledge wiki. An LLM reads each source once, at ingest, and
writes what it learned permanently into pages under wiki/entities/, wiki/concepts/ and
wiki/synthesis/; wiki/sources/ holds one immutable page per source. Nothing is retrieved
at query time, so a page is only as good as what was written into it — which is what you
are here to fix.

Start with page_report. It measures what is mechanically wrong with a page (empty
sections, duplicated paragraphs, summary drift, dumping grounds, dead or split links,
sections too long for any tool to consolidate). Those are the findings whose repair is a
judgement, which is the whole reason this server exists.

Rules the guards enforce, so you do not have to discover them by refusal:

- wiki/sources/ pages are READ-ONLY, and so are wiki/index.md and wiki/log.md. A source
  page is the snapshot of what a source said; editing one rewrites the evidence a
  synthesis was drawn from. raw/ is not reachable from here at all.
- Never write a markdown link into a page. Links are generated: one autolinker owns every
  internal link in the wiki, matching page titles, and hand-written ones are stripped. Write
  the subject's name as plain prose and it will be linked.
- The '## Sources' section is rendered from frontmatter. Do not write or edit it.
- Headings are plain text: no links, no heading repeating the page's own title, every page
  opens with '# <title>' and its sections are '##'. A trailing date qualifier is dropped
  for you ('## Fiscal Challenges (2026)' becomes '## Fiscal Challenges'); a heading that
  OPENS with a year is a named event and is kept ('## 2026 Midterm Elections').
- Prefer replace_passage. write_page re-emits the whole page, which is honest under about
  128KB and wasteful or impossible above it; quoting the passage you are changing costs a
  few hundred characters instead.
- Every write is revertable at /wiki/<path>/history, including a merge's deleted page.
"""

#: The extra paragraph a curate-keyed client gets. Kept out of `INSTRUCTIONS` for
#: `tools_for`'s reason: describing a tool the key cannot call is worse than silence,
#: because the model spends a call discovering the refusal.
CURATE_INSTRUCTIONS = """\
You also hold the curation tools, which are the two operations with wiki-wide reach:
merge_pages deletes a page, and rename_page rewrites every inbound link to it. Both take
dry_run, merge_pages defaults to it, and a merge refuses while the loser still says
anything the survivor does not — that refusal, listing the lines, is the useful output.
find_duplicate_pages is the report to read before deciding a merge is right at all.

create_page is here too, and it is what makes splitting an oversized page possible:
write_page only ever replaces a page that exists. Moving detail off a page is the repair
for a section too long for any tool to consolidate — write the destination first and
confirm it, then shrink the source.

set_page_fields changes aliases, no_autolink and deprecated without rewriting the page, so
it works at any size. Two settings it exists for: a page whose title is also a common word
bleeds onto ordinary prose and wants no_autolink; a page prose names a way its title does
not wants that spelling as an alias, which is also how a dated page ('2026 Midterm
Elections') catches the variants of its name instead of a third page being created for
them.
"""


def server_version(client) -> str:
    """Which code is answering, for the handshake's `serverInfo.version`.

    That field was hardcoded `"1"` for months, so the protocol's own identity slot said
    nothing. Asked *"is there a version mcp call so you can confirm we're all speaking the
    same language?"* — there is, and the honest answer was that it existed and was useless.

    The value travels on the CLIENT object, the same duck-type channel as `curate_key` and
    `budget`, because this module must not import the server: `NoSecondWriterTest` asserts
    that every tool's data arrives over HTTP, and reading the jail's `.version` directly
    would be exactly the second-reader shape that test exists to forbid. A stdio client
    launched on somebody's laptop legitimately does not know, so "unknown" is a real answer
    rather than a failure.
    """
    return str(getattr(client, "server_version", "") or "unknown")


def version_stamp(client) -> str:
    """One line naming the running code and how many tools this credential is offered.

    **This is the only part of the handshake a model reliably SEES.** A client shows
    `instructions`; it does not generally show `serverInfo`. A whole session went into
    establishing what the server was advertising — the log said 11 tools while two separate
    clients listed the pre-deploy 8 — and nothing reachable from inside a client could
    answer it, because a catalogue is fixed when the connection is established.

    It detects staleness from both directions, which is what makes it worth the bytes:

    - The handshake is OLD → this names an old version, and comparing it with the deployed
      one settles it in a step instead of an hour.
    - The handshake is CURRENT but tools went missing → the count disagrees with what the
      client can actually see, which points at the client rather than the server.

    It cannot diagnose its own absence: a session whose catalogue predates this line will
    not have the line either, so the bootstrap only ever bites once.
    """
    return (f"This server is running version {server_version(client)}, and is offering "
            f"your credential {len(tools_for(client))} tools. If the tools you can see "
            f"disagree with that count, your client's catalogue is stale rather than the "
            f"server being wrong — a catalogue is fixed when the connection is "
            f"established, so reconnecting is what refreshes it.\n")


def instructions_for(client) -> str:
    """Orientation for this client's tier. Mirrors `tools_for` and for the same reason."""
    if getattr(client, "curate_key", ""):
        return version_stamp(client) + "\n" + INSTRUCTIONS + "\n" + CURATE_INSTRUCTIONS
    return version_stamp(client) + "\n" + INSTRUCTIONS


def tools_for(client) -> list:
    """What this client can actually do. **Curation tools are advertised only when the
    curate key is present**, because a tool that always answers 501 NOT_CONFIGURED is
    worse than one that is not offered: the model spends a call discovering it, and the
    refusal names no move it can make."""
    return TOOLS + (CURATE_TOOLS if getattr(client, "curate_key", "") else [])


def call_tool(client: Client, name: str, args: dict) -> str:
    if name == "read_page":
        r = client.get("/api/mcp/read", path=args.get("path", ""),
                       section=args.get("section", ""),
                       offset=args.get("offset", -1))
        return r.get("content", "")
    if name == "search_wiki":
        r = client.get("/api/mcp/search", q=args.get("query", ""),
                       limit=args.get("limit", 20))
        if not r.get("results"):
            return f"No pages matched {args.get('query','')!r}."
        return json.dumps(r["results"], indent=1)
    if name == "page_report":
        r = client.get("/api/mcp/report", path=args.get("path", ""))
        return json.dumps(r, indent=1, default=str)
    if name == "replace_passage":
        r = client.post("/api/mcp/replace", path=args.get("path", ""),
                        old_text=args.get("old_text", ""),
                        new_text=args.get("new_text", ""))
        return (f"{r.get('result') or 'done'}\n\nRevert at {r.get('revert','')}"
                if r.get("ok") else json.dumps(r))
    if name == "write_page":
        r = client.post("/api/mcp/write", path=args.get("path", ""),
                        content=args.get("content", ""),
                        acknowledge_shrink=bool(args.get("acknowledge_shrink")))
        return (f"Wrote {r.get('bytes', 0):,} chars to {r.get('path','')}. "
                f"{r.get('autolink') or 'No links changed.'}\n\n"
                f"Revert at {r.get('revert','')}" if r.get("ok") else json.dumps(r))
    if name == "find_duplicate_pages":
        r = client.get("/api/mcp/duplicates", match=args.get("match", ""),
                       offset=args.get("offset", 0), limit=args.get("limit", 0))
        total = r.get("groups_total", 0)
        shown, offset = len(r.get("groups") or []), r.get("offset", 0)
        kind = r.get("match", "all")
        if not r.get("groups"):
            if offset and total:
                # An empty page PAST the end is how a pager finds out it is done, so it
                # must not read as "none found" — which is the same sentence a genuinely
                # empty report gives.
                return (f"No groups at offset {offset}: there are {total} "
                        f"{'' if kind == 'all' else kind + ' '}group(s), so that is the "
                        f"end of the list.")
            return ("No duplicate-looking page titles found."
                    if kind == "all" else f"No {kind} groups found.")
        head = (f"{total} {'' if kind == 'all' else kind + ' '}group(s), "
                f"{r.get('pages_total', 0)} pages. Biggest first")
        if total > shown:
            # **Say which slice this is and how to get the next one.** The old line said
            # only "(showing 15)", so a caller looking at a 145-group report was told its
            # answer was partial and given no way to see the rest — which is the gap this
            # whole change is about.
            last = offset + shown
            head += f" (showing {offset + 1}-{last}"
            if last < total:
                head += f"; offset={last} for the next"
            head += ")"
        if kind == "all" and r.get("groups_scanned", 0) and total > shown:
            head += ". match='plural' reaches the singular/plural pairs directly"
        return head + ":\n" + json.dumps(r["groups"], indent=1)
    if name == "merge_pages":
        r = client.post("/api/mcp/curate/merge",
                        loser=args.get("loser", ""), survivor=args.get("survivor", ""),
                        carry=bool(args.get("carry")),
                        strict_summary=bool(args.get("strict_summary")),
                        # Mirror the server's default rather than inventing one: a
                        # destructive call whose default differs between the two halves is
                        # how you delete a page you meant to preview.
                        dry_run=True if args.get("dry_run") is None
                        else bool(args.get("dry_run")))
        return json.dumps(r, indent=1, default=str)
    if name == "cite_sources":
        r = client.post("/api/mcp/cite", path=args.get("path", ""),
                        sources=args.get("sources") or [])
        return json.dumps(r, indent=1, default=str)
    if name == "set_utility_tag":
        r = client.post("/api/mcp/tag", path=args.get("path", ""),
                        tag=args.get("tag", ""), on=bool(args.get("on", False)))
        return json.dumps(r, indent=1, default=str)
    if name == "which_source":
        r = client.get("/api/mcp/which-source", path=args.get("path", ""),
                       passage=args.get("passage", ""))
        return json.dumps(r, indent=1, default=str)
    if name == "create_page":
        r = client.post("/api/mcp/curate/create",
                        path=args.get("path", ""), title=args.get("title", ""),
                        content=args.get("content", ""))
        return json.dumps(r, indent=1, default=str)
    if name == "rename_page":
        r = client.post("/api/mcp/curate/rename",
                        path=args.get("path", ""), new_path=args.get("new_path", ""),
                        new_title=args.get("new_title", ""),
                        dry_run=bool(args.get("dry_run")))
        return json.dumps(r, indent=1, default=str)
    if name == "set_page_fields":
        # Built conditionally rather than defaulted: the route distinguishes "leave this
        # field alone" from "set it false", so passing False for an absent boolean would
        # clear a flag nobody asked about.
        _kw = {k: args[k] for k in ("add_aliases", "remove_aliases",
                                    "no_autolink", "deprecated")
               if args.get(k) is not None}
        r = client.post("/api/mcp/curate/fields", path=args.get("path", ""), **_kw)
        return json.dumps(r, indent=1, default=str)
    raise ApiError(f"unknown tool: {name}")


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------
#
# Hand-rolled on purpose. requirements.txt is "flask, markdown — nothing else; API calls
# use stdlib urllib", and the framing here is a length-delimited header plus a JSON body.
# Adding a dependency to write eighty lines would be the more expensive choice.

def _respond(obj) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _result(req_id, result) -> None:
    _respond({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id, code, message) -> None:
    _respond({"jsonrpc": "2.0", "id": req_id,
              "error": {"code": code, "message": message}})


def handle_message(client, msg: dict):
    """Dispatch one JSON-RPC message and RETURN its reply, or None for a notification.

    **Returning rather than printing is what lets two transports share one dispatch.**
    This module is a stdio server — a process an MCP client launches on the machine it is
    running on — and that shape cannot be reached from a phone or from an account-level
    connector on claude.ai, which connects OUT to an HTTPS URL. `serve.py` therefore
    serves the same protocol at `/mcp`, and it calls this function: a second copy of
    "what does tools/call do" is how the two would come to answer differently about which
    tools exist or what a refusal looks like, which is this project's most-repeated bug.

    A NOTIFICATION (no `id`) must get no reply at all — answering one is a protocol error
    that some clients treat as fatal, and `notifications/initialized` is the first thing
    every client sends.
    """
    method = msg.get("method") or ""
    req_id = msg.get("id")
    if req_id is None:
        return None

    def _ok(result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if method == "initialize":
        # **Echo the version the client asked for when it looks like one.** The spec says
        # to answer with the requested version if we support it and another if not, and
        # this server is version-agnostic in practice: it serves tools and nothing whose
        # wire shape has changed across these revisions. Answering with our own constant
        # instead is how a client two revisions newer gets told "no" by a server that
        # would have worked. Anything that is not a date-shaped string is ignored rather
        # than reflected, so a client cannot make us claim nonsense.
        want = (msg.get("params") or {}).get("protocolVersion")
        version = want if want in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return _ok({
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "lobotomy", "version": server_version(client)},
            # The protocol's own slot for server documentation, and the only one a
            # connector reads before its first tool call. See `INSTRUCTIONS`.
            "instructions": instructions_for(client),
        })
    if method == "server/discover":
        # The stateless replacement for the `initialize` handshake (SEP-2575), added in
        # protocol revision 2026-07-28, which servers MUST implement. Observed in the live
        # log as `JSON-RPC error -32601: method not found: server/discover` — a connector
        # probing for it, falling back cleanly, and telling us we are an era behind.
        #
        # **`supportedVersions` names the versions we ACTUALLY serve, not the revision that
        # introduced this method**, and that is the whole judgement here. Answering
        # "2026-07-28" would claim the modern era wholesale: no handshake, a protocol
        # version in every request's `_meta`, an `MCP-Protocol-Version` header validated
        # against it with `-32020` on mismatch, a required `Mcp-Method` header, `-32022`
        # for an unsupported version, and 404 for an unknown method. We implement none of
        # that. This file already records what claiming an unread wire shape costs — the
        # server was built for the wrong transport entirely — so the honest answer is the
        # one a modern client can act on: it learns we are legacy-era and uses `initialize`,
        # which is exactly what it already does successfully.
        #
        # Identity goes in `_meta` under the namespaced key, NOT a top-level `serverInfo`.
        # That is the one field a reasonable guess gets wrong, and it was read from the
        # spec rather than inferred from `initialize`'s shape.
        return _ok({
            "resultType": "complete",
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "capabilities": {"tools": {}},
            "_meta": {"io.modelcontextprotocol/serverInfo":
                      {"name": "lobotomy", "version": server_version(client)}},
            "instructions": instructions_for(client),
            # Caching hints are MANDATORY on a `resultType: "complete"` result.
            #
            # **`private`, where the spec's own example says `public`** — because this
            # answer is scoped to the presented CREDENTIAL: a curate key is told about
            # `merge_pages` and a write key is not, so a shared cache could serve one
            # client's advertisement to another.
            #
            # **`ttlMs: 0`, deliberately, and the live symptom is the argument.** The
            # advertised set changes the moment a key is generated or revoked, and this
            # tier's own rule is that advertising a tool which then answers 403 is worse
            # than not advertising it — the model spends a call discovering a tool it was
            # never given. A stale catalogue is exactly what was observed: a connector
            # still showing the eight tools from before three were added. The response
            # costs well under a millisecond, so there is nothing to buy by caching it.
            "ttlMs": 0,
            "cacheScope": "private",
        })
    if method == "tools/list":
        return _ok({"tools": tools_for(client)})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        try:
            text = call_tool(client, name, args)
        except ApiError as e:
            # isError, not a JSON-RPC error: a refusal is a RESULT the model should read
            # and act on, and every guard here is written to name the call that works.
            return _ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:                        # noqa: BLE001 — never kill the loop
            return _ok({"content": [{"type": "text",
                                     "text": f"{type(e).__name__}: {e}"}],
                        "isError": True})
        return _ok({"content": [{"type": "text", "text": text}]})
    if method == "ping":
        return _ok({})
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def handle(client: Client, msg: dict):
    """The stdio wrapper: dispatch one message and write the reply to stdout."""
    reply = handle_message(client, msg)
    if reply is not None:
        _respond(reply)


def serve_stdio(client: Client, stdin=None, stdout=None) -> int:
    """Read newline-delimited JSON-RPC from stdin until EOF.

    One malformed line must not end the session: a client that sends a bad frame is a
    client with a bug, and dying takes every working tool down with it.
    """
    stream = stdin if stdin is not None else sys.stdin
    for line in stream:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _error(None, -32700, "parse error")
            continue
        if not isinstance(msg, dict):
            _error(None, -32600, "invalid request")
            continue
        handle(client, msg)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--key-file", default=DEFAULT_KEY_FILE,
                    help=f"JSON file holding base_url, mcp_key and budget (default "
                         f"{DEFAULT_KEY_FILE}). Generated for you by /settings. Must be "
                         f"owner-readable only. The key is never a command-line argument: "
                         f"an argument is visible in ps and lands in shell history.")
    ap.add_argument("--base-url", default="",
                    help="override the base URL from the key file")
    ap.add_argument("--budget", type=int, default=0,
                    help=f"this client's output budget in tokens (default "
                         f"{DEFAULT_BUDGET_TOKENS}). Four server-side guards scale with "
                         f"it; the server clamps an absurd value rather than trusting it.")
    args = ap.parse_args(argv)

    # The key file is the source. When it is absent, fall back to the server's own
    # config.json — that is the "running on the jail" case, where the same key is already
    # on disk and copying it into a second file would be ceremony. Only ONE of the two is
    # consulted, so there is never a question of which half came from where.
    try:
        cfg = load_client_config(args.key_file)
        source = str(Path(args.key_file).expanduser())
    except ConfigError as e:
        cfg = load_server_config()
        source = "the server's config.json"
        if not cfg:
            ap.error(str(e))

    key = str(cfg.get("mcp_key") or "").strip()
    curate = str(cfg.get("curate_key") or "").strip()
    base_url = (args.base_url or cfg.get("base_url") or "").strip()
    budget = args.budget or int(cfg.get("budget") or DEFAULT_BUDGET_TOKENS)

    if not key:
        ap.error(f"no mcp_key in {source}. Generate one on /settings.")
    if not base_url:
        ap.error(f"no base_url in {source} — add it, or pass --base-url.")
    client = Client(base_url, key, budget)
    client.curate_key = curate
    return serve_stdio(client)


if __name__ == "__main__":
    sys.exit(main())
