#!/usr/bin/env python3
"""Shared LLM agent logic used by both the CLI (wiki.py) and web server (serve.py)."""

import collections
import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Generator

log = logging.getLogger("lobotomy.agent")

sys.path.insert(0, str(Path(__file__).parent))
from config import cfg_get, cfg_int, cfg_api_key, cfg_provider, cfg_active_provider

# RPM rate-limit tracking (shared across threads)
_request_times: collections.deque = collections.deque()
_rpm_lock = threading.Lock()

REPO_ROOT = Path(__file__).resolve().parent.parent
WIKI_DIR  = REPO_ROOT / "wiki"
RAW_DIR   = REPO_ROOT / "raw"

# ---------------------------------------------------------------------------
# Provider presets
# ---------------------------------------------------------------------------

PROVIDERS = {
    "gemini": {
        "base_url":      "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.0-flash",
    },
    "openai": {
        "base_url":      "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
    },
    "groq": {
        "base_url":      "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
    },
    "ollama": {
        "base_url":      "http://localhost:11434/v1",
        "default_model": "llama3.2",
        "api_key":       "ollama",
    },
    "openrouter": {
        "base_url":      "https://openrouter.ai/api/v1",
        "default_model": "google/gemini-2.0-flash-exp:free",
    },
}


def get_client_and_model():
    """Return (client_dict, model_name, error_string_or_None).
    client_dict has keys: api_key, endpoint.
    """
    provider_name = cfg_active_provider()
    preset        = PROVIDERS.get(provider_name, PROVIDERS["openai"])

    p        = cfg_provider(provider_name)
    api_key  = cfg_api_key(provider_name) or preset.get("api_key", "")
    base_url = (p.get("api_base") or cfg_get("llm", "api_base") or preset.get("base_url", "https://api.openai.com/v1")).rstrip("/")
    model    = p.get("model") or cfg_get("llm", "model") or preset["default_model"]

    if not api_key:
        return None, None, (
            f"No API key for provider '{provider_name}'.\n"
            f"  Set llm.providers.{provider_name}.api_key in config.json."
        )

    client = {"api_key": api_key, "endpoint": f"{base_url}/chat/completions"}
    return client, model, None


# ---------------------------------------------------------------------------
# Minimal HTTP client for OpenAI-compatible APIs
# ---------------------------------------------------------------------------

class _LLMError(Exception):
    def __init__(self, msg: str, retryable: bool = False, retry_after: float = None,
                 long_backoff: bool = False, rate_limited: bool = False):
        super().__init__(msg)
        self.retryable    = retryable
        self.retry_after  = retry_after
        # A daily quota will not clear on the normal retry ladder's timescale (seconds to
        # a few minutes) — it resets on its own schedule, hours away. Still worth retrying
        # (unattended, so it self-heals whenever that happens) but at a much coarser
        # interval; see _daily_quota_poll_interval().
        self.long_backoff = long_backoff
        # True only for 429. Quotas on Gemini's free tier are per-model, so a 429 says
        # "this model is exhausted" rather than "the provider is down" — which is what
        # makes falling back to another model worth trying (_post_with_fallback). Every
        # other retryable error (500, timeout, connection reset) is provider-wide and a
        # different model would fail identically, so only this flag triggers a fallback.
        self.rate_limited = rate_limited


_QUOTA_ID_RE = re.compile(r'"quotaId"\s*:\s*"([^"]+)"')


def _quota_id(raw_body: str) -> str:
    """The quota a 429 body names, e.g. `GenerateRequestsPerDayPerProjectPerModel-FreeTier`.

    The one fact the body supplies that nothing else in the log does. Everything around it
    is already said: the HTTP line names the status, the next line names the model and its
    cooldown, and the fallback warning names per-minute vs per-day. So this is extracted and
    the rest of the body is dropped.

    A body can carry several violations, and ALL of them are returned, comma-joined. The
    `PerDay` test below is over this string, and a body naming a per-minute violation first
    and a per-day one second must still take the long-backoff path — taking only the first
    match would have made the coarse retry interval depend on the order Google listed them.
    """
    seen = []
    for q in _QUOTA_ID_RE.findall(raw_body or ""):
        if q not in seen:
            seen.append(q)
    return ", ".join(seen)


def _llm_post(endpoint: str, api_key: str, payload: dict) -> dict:
    """POST payload to an OpenAI-compatible chat/completions endpoint."""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # Payload size is logged because token-per-minute quotas are hit by large requests
    # long before request-per-minute quotas are, and the two look identical from outside.
    log.debug("LLM POST %s model=%s messages=%d payload=%dKB (~%dk tokens)",
              endpoint, payload.get("model", "?"), len(payload.get("messages", [])),
              len(data) // 1024, len(data) // 4000)
    req  = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type":  "application/json",
            "User-Agent":    "llm-wiki/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            log.debug("LLM response ok: choices=%d", len(result.get("choices", [])))
            return result
    except urllib.error.HTTPError as e:
        body = {}
        raw_body = ""
        try:
            raw_body = e.read().decode("utf-8", errors="replace")
            body = json.loads(raw_body)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass
        msg = (
            body.get("error", {}).get("message", "") if isinstance(body, dict) else ""
        ) or e.reason or f"HTTP {e.code}"
        retry_after = None
        try:
            ra = e.headers.get("Retry-After")
            if ra:
                retry_after = float(ra)
        except (TypeError, ValueError):
            pass
        code = e.code
        if code == 429:
            # One line, not the body. Everything a reader does with a 429 is already said
            # elsewhere: the next log line names the model and how long it is skipped for,
            # and whether that was a daily quota. The body's one unique contribution is
            # WHICH quota was hit — per-minute requests, input tokens, or per-day — which
            # is the only thing that distinguishes "throttle harder" from "send smaller
            # requests" from "nothing you can do until it resets". So that is all that is
            # kept. The full payload was 1,200 characters of nested JSON per occurrence,
            # several times a minute on a free tier.
            # `msg` is "Too Many Requests" on Gemini — the body is a LIST there, so the
            # dict-shaped extraction above falls through to e.reason — but a provider that
            # does return the error object hands back the whole multi-line quota blurb,
            # URLs and all. First line, capped, or this becomes the dump it replaced.
            _brief = msg.strip().splitlines()[0][:160] if msg else "rate limited"
            log.warning("LLM HTTP 429: %s [%s, payload %dKB]",
                        _brief, _quota_id(raw_body) or "quota unnamed", len(data) // 1024)
        else:
            log.warning("LLM HTTP %d: %s", code, msg)
        if code == 401:
            raise _LLMError("Authentication failed — check llm.api_key in config.json.")
        if code == 403:
            raise _LLMError("Permission denied — API key may lack access to this model.")
        if code == 404:
            raise _LLMError("Model not found — check llm.model in config.json.")
        if code == 400:
            # Include raw response for debugging 400 errors
            detail = f"{msg}\n{raw_body}" if raw_body and raw_body != msg else msg
            raise _LLMError(f"Bad request: {detail}")
        if code == 429:
            # A per-day quota won't clear on the normal retry ladder's timescale (seconds
            # to minutes) — it resets on its own schedule, hours away. A single-user queue
            # blocking on this is fine (every job would fail identically regardless of
            # order), so the right behavior is to keep retrying unattended rather than give
            # up — just at a much coarser interval, so it self-heals once quota resets
            # without hammering the API every 60s for hours in the meantime (previously
            # observed: 226+ attempts, 3+ hours, before phase 1 would even exhaust).
            if "PerDay" in _quota_id(raw_body):
                raise _LLMError(
                    f"Daily API quota exhausted — will keep retrying at a slower interval "
                    f"until it resets. Detail: {msg}",
                    retryable=True, long_backoff=True, rate_limited=True,
                )
            raise _LLMError(f"Rate limited: {msg}", retryable=True, retry_after=retry_after,
                            rate_limited=True)
        if code >= 500:
            raise _LLMError(f"Server error {code}: {msg}", retryable=True)
        raise _LLMError(f"HTTP {code}: {msg}")
    except urllib.error.URLError as e:
        log.warning("LLM connection error: %s", e.reason)
        raise _LLMError(f"Connection error: {e.reason}", retryable=True)
    except TimeoutError:
        log.warning("LLM request timed out (120s)")
        raise _LLMError("Request timed out — provider too slow.", retryable=True)
    except OSError as e:
        log.warning("LLM network error: %s", e)
        raise _LLMError(f"Network error: {e}", retryable=True)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
_RAW_READ_LIMIT  = 60_000  # chars for raw source files
_WIKI_READ_LIMIT = 20_000  # chars for wiki pages — generous but prevents context blowout
# Chars of each section quoted in the outline a too-large wiki page returns instead of its
# text. Enough to see what the section already covers — which is what decides where a new
# fact goes — without quoting it.
_OUTLINE_PREVIEW = 200


_WIKI_META_STEMS = {"log", "index"}

def _set_fm_field(content: str, field: str, line: str) -> str:
    """Set one frontmatter field to an exact line — replacing it if present, otherwise
    inserting it just before the closing `---`.

    Deliberately does NOT anchor on a sibling field. The previous implementation
    re-inserted a restored `created:` immediately after `updated:`, which silently did
    nothing whenever the LLM had omitted `updated:` too — so a page with a perfectly good
    created: date on disk lost it, and then had nothing to restore from on every
    subsequent write. Inserting relative to the frontmatter block itself has no such
    dependency.
    """
    import re
    if re.search(r"^" + re.escape(field) + r":", content, re.MULTILINE):
        # lambda replacement: `line` may contain backslashes or \g-like sequences that
        # re.sub would otherwise interpret as group references.
        return re.sub(r"^" + re.escape(field) + r":.*", lambda _m: line,
                      content, flags=re.MULTILINE, count=1)
    m = re.match(r"^---\s*\n.*?\n(---\s*\n)", content, re.DOTALL)
    if not m:
        return content
    at = m.start(1)
    return content[:at] + line + "\n" + content[at:]


def _drop_fm_field(content: str, field: str) -> str:
    """Remove one frontmatter field's line. `_set_fm_field`'s inverse, and scoped to the
    frontmatter block for the reason that one inserts relative to it: a `todo:` written in
    the BODY is prose a page might legitimately contain, and deleting a line out of someone's
    text is not what a metadata edit may do."""
    import re
    m = re.match(r"^---\s*\n(.*?\n)(---\s*\n)", content, re.DOTALL)
    if not m:
        return content
    fm = re.sub(r"^" + re.escape(field) + r":.*\n", "", m.group(1),
                count=1, flags=re.MULTILINE)
    return content[:m.start(1)] + fm + content[m.end(1):]


def _normalize_capture_url(url: str) -> str:
    """Unwrap a browser reader-mode URL to the real article URL.

    Firefox Reader View sets location.href to `about:reader?url=<percent-encoded>`, so a
    bookmarklet or share-sheet capture made while actually reading an article records the
    reader wrapper instead of the article. That value then flows into the raw file's and
    source page's `url:` frontmatter, where it breaks the Original-article link, the
    reading-list link, and the `## Sources` entry that _inject_sources_section renders
    from it. Normalize once, at capture.
    """
    if not url:
        return url
    m = re.match(r"^about:reader\?(.*)$", url.strip(), re.IGNORECASE | re.DOTALL)
    if not m:
        return url
    import urllib.parse
    inner = urllib.parse.parse_qs(m.group(1)).get("url", [""])[0].strip()
    return inner if inner.startswith(("http://", "https://")) else url


def _strip_system_fm_fields(text: str) -> str:
    """Remove created:/raw_source: from frontmatter — system-managed, the LLM has no use
    for them. Shared by _read_file (what the LLM sees) and _update_file's read-coverage
    check (how much of the page the LLM has actually seen), so both measure length the
    same way — no false "you haven't read the whole thing" nagging over a few stripped
    frontmatter chars neither side cares about.
    """
    import re as _re2
    m = _re2.match(r'^(---\s*\n)(.*?\n)(---\s*\n)', text, _re2.DOTALL)
    if not m:
        return text
    stripped_fm = _re2.sub(r'^(created|raw_source):[ \t]*.*\n?', '', m.group(2), flags=_re2.MULTILINE)
    return m.group(1) + stripped_fm + m.group(3) + text[m.end():]


def _elsewhere_hint(p: Path) -> str:
    """" It exists at wiki/<other>/<name>" when the same slug is filed in another
    subdirectory — the usual reason a path is missing is that the page was looked for as a
    concept and filed as an entity, or the reverse. Empty string when there is no such
    page, so it can be appended to any not-found message unconditionally."""
    if p.suffix != ".md":
        return ""
    other = [f"wiki/{sd}/{p.name}" for sd in ("entities", "concepts", "synthesis", "sources")
             if (WIKI_DIR / sd / p.name).exists() and (WIKI_DIR / sd / p.name) != p]
    return f" It exists at {', '.join(other)} — use that path instead." if other else ""


def _page_section_names(body: str, title: str = "") -> "list[tuple]":
    """(level, name) for every heading that is a real section of the page.

    Excludes the page's own H1 and the generated ## Sources. Neither is a section anything
    should be written to, and listing them is not harmless: read_section's not-found reply
    was built from a bare findall, so a page whose H1 is "Donald Trump" offered
    "Donald Trump" as a section to update. The model then either wastes a round or edits
    the title line.
    """
    skip = {"sources"} | ({title.strip().lower()} if title else set())
    out = []
    for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
        name = m.group(2).strip()
        if name.lower() in skip or len(m.group(1)) == 1:
            continue
        out.append((len(m.group(1)), name))
    return out


def output_budget_tokens() -> int:
    """How many tokens the CALLER of this session can emit in one response.

    **The budget is a property of who is driving, not of `config.json`.** Four guards
    derive a threshold from it — `_section_rewritable`, `_read_file`'s `_rewritable` and
    whole-page steer, and `update_section`'s shrink refusal — and every one of them read
    `cfg_int("llm", "max_tokens")` directly. That is right for the configured provider
    and wrong for any other caller, which is the whole point of `mcp_server.py`: a client
    with a far larger budget was being refused a rewrite **it can actually perform**, and
    the sections where that bites are exactly the RATCHET ones nothing else can repair.

    So a guard whose own docstring says the limit is "what the model can emit in one
    response" has to ask which model. Config is the default, never the answer.

    Note it is deliberately NOT cleared by `init_session()`, which is the opposite of
    `write_reason`'s rule and for the opposite reason: a write reason belongs to one JOB
    and leaking it mislabels the next one's history, while a budget belongs to the
    CONNECTION — the thread serving an MCP request keeps it for that request however many
    sessions the request starts.
    """
    v = getattr(_tl, "_output_budget_tokens", None)
    return int(v) if v else cfg_int("llm", "max_tokens", default=16384)


def output_budget_chars() -> int:
    """The caller's output budget in characters. ~4 chars per token, as the guards assume."""
    return output_budget_tokens() * 4


#: Hard ceiling on a caller-declared budget. A client is trusted to know its own limit,
#: but not to disable a guard by claiming an absurd one: every threshold here scales with
#: this, so an unbounded value turns the shrink refusal and the read caps off entirely.
#: 400k tokens is past any current model's single-response output and still finite.
_MAX_OUTPUT_BUDGET_TOKENS = 400_000


def set_output_budget_tokens(n) -> None:
    """Declare the caller's output budget for this thread. Clamped, never trusted raw."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return
    if n <= 0:
        _tl._output_budget_tokens = None
        return
    _tl._output_budget_tokens = min(n, _MAX_OUTPUT_BUDGET_TOKENS)


@contextlib.contextmanager
def output_budget(n):
    """Scope a caller's budget to one block, restoring whatever was set before.

    `write_reason`'s shape, for `write_reason`'s reason: serve.py's threads are reused
    between requests, so a budget set and not restored would apply to whatever that
    thread served next — an ingest silently running with an MCP client's limits.
    """
    prev = getattr(_tl, "_output_budget_tokens", None)
    set_output_budget_tokens(n)
    try:
        yield
    finally:
        _tl._output_budget_tokens = prev


def _section_rewritable(cmp_len: int) -> bool:
    """Can the model re-emit a section of this size, with its additions, in one response?

    The same rule `_read_file` applies to a whole page (`_rewritable`), applied to a
    section: at most half the output budget, so there is room for what is being added.
    Deliberately that existing rule rather than a new constant — three places now ask
    "can this be rewritten whole", and a fourth threshold is a fourth thing to drift.

    The budget is the CALLER's — see `output_budget_tokens`.
    """
    return cmp_len <= output_budget_chars() // 2


def _section_outline(text: str, preview: int = 200, max_blocks: int = 60) -> str:
    """A section's own shape: each block, its size, and its opening `preview` chars.

    `_page_outline` one level down, for a section too long to quote. A section's blocks
    are its paragraphs and its list items, which is what the agent needs in order to say
    "the thing I am adding is already covered in the fourth bullet" without being handed
    twenty thousand tokens it cannot act on.

    **`max_blocks` is load-bearing, not tidiness.** Bounding each block's preview bounds
    nothing overall: the shape this exists for is a section that grew one bullet per
    ingest, so 500 short bullets would outline to a payload LARGER than the text it is
    standing in for — a cap that makes the expensive case more expensive. The first
    version of this had exactly that hole.
    """
    blocks, buf = [], []
    for line in text.splitlines():
        if _TL_BULLET_LIKE.match(line) or not line.strip():
            if buf:
                blocks.append("\n".join(buf))
                buf = []
            if line.strip():
                buf = [line]
        else:
            buf.append(line)
    if buf:
        blocks.append("\n".join(buf))
    flats = [f for f in (" ".join(b.split()) for b in blocks) if f]
    # Shorter previews when there are many blocks, so the whole outline stays bounded
    # whatever shape the section grew into.
    if len(flats) > max_blocks // 3:
        preview = max(60, preview // 2)
    lines = []
    for flat in flats[:max_blocks]:
        shown = flat[:preview]
        more = f" …[+{len(flat) - len(shown):,} more chars]" if len(flat) > len(shown) else ""
        lines.append(f"  - ({len(flat):,} chars) {shown}{more}")
    if len(flats) > max_blocks:
        lines.append(f"  … and {len(flats) - max_blocks:,} more block(s), not listed. "
                     f"A section with this many blocks is a page waiting to be split.")
    return "\n".join(lines) if lines else "  (no content)"


#: A line that starts a block of its own in `_section_outline`: a bullet or a numbered
#: row. Looser than `_TL_BULLET_RE`, which parses a timeline entry — this only has to
#: decide where one block ends and the next begins.
_TL_BULLET_LIKE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


def _section_handback(path: str, section: str, heading: str, text: str) -> str:
    """A section's content for a reply, quoted whole or outlined when it is too long.

    **Two doors hand a section back and both dumped it unbounded**, which is how an
    ingest was handed 93,637 characters of `donald-trump.md` § "Key Policies & Actions
    (2026)" and then asked to rewrite it. `max_tokens` is 16,384, so the output budget is
    ~65,536 chars: the section was 1.4× everything the model can emit in one response. It
    read all of it, could not reproduce it, and sent 895 chars — which the shrink guard
    correctly refused. Reported as *"he read it and then tried to nuke it?!?"*; it was
    not a misbehaving model, it was the only move available to one.

    Two costs, and the quiet one is worse. The obvious one is ~23,000 tokens re-sent on
    every remaining round of that ingest, which at `max_rpm: 1` is the most expensive
    thing in the run. The quiet one is that the payload CANNOT be acted on as a rewrite,
    so the bytes buy a refusal rather than a merge — the `read_file` outline lesson
    exactly, in the one reader that never learned it.

    `read_section` and `update_section`'s unread refusal share this, because capping one
    alone routes the model straight into the other and nothing would have changed. The
    rule is `_section_rewritable`, which is `_read_file`'s own whole-page rule.
    """
    if _section_rewritable(_unlinked_len(text)):
        return f"{heading}\n{text}"
    return (
        f"{heading}\n"
        f"[This section is {_unlinked_len(text):,} chars of prose — more than half of "
        f"what you can emit in one response, so it is NOT quoted here and you cannot "
        f"rewrite it whole. Its blocks are listed below so you can see what it already "
        f"covers.]\n\n"
        f"{_section_outline(text)}\n\n"
        f"[To add new material here call append_section(path='{path}', "
        f"section='{section}', text=…) with ONLY the new material — an update_section "
        f"rewrite of this section will be refused, because any version short enough for "
        f"you to send discards most of it. If what you have to add is already "
        f"covered by one of those blocks, add nothing. If it is a subject of its own, "
        f"give it its own page instead, which is the better answer for a section this "
        f"size.]"
    )


def _page_outline(body: str, title: str = "", preview: int = 0) -> str:
    """The page's shape: every section, its size, and optionally its opening `preview`
    chars. Shared by read_file (for a page too large to quote) and by read_section's
    not-found reply, so the two cannot disagree about what a page contains."""
    marks = list(re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE))
    keep = {n for _, n in _page_section_names(body, title)}
    lines = []
    for i, m in enumerate(marks):
        name = m.group(2).strip()
        if name not in keep:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        sec = body[m.end():end].strip()
        head = "#" * len(m.group(1)) + f" {name}"
        if not sec:
            lines.append(f"{head}  (empty)")
        elif preview:
            flat = " ".join(sec.split())
            shown = flat[:preview]
            more = f" …[+{len(flat) - len(shown):,} more chars]" if len(flat) > len(shown) else ""
            lines.append(f"{head}  ({len(sec):,} chars)\n    {shown}{more}")
        else:
            lines.append(f"{head}  ({len(sec):,} chars)")
    return "\n".join(lines) if lines else "(no sections)"


def _read_file(path: str, offset: int = -1) -> "str | list":
    """Return a string, or a list of content blocks for image/image-only PDF."""
    p = REPO_ROOT / path
    if not p.exists():
        # A bare "not found" makes the agent guess again, and the guess it needs is
        # usually one directory over: the page exists, under the same slug, filed as an
        # entity when it was looked for as a concept. Naming it costs a directory check
        # and saves a round.
        _hint = _elsewhere_hint(p)
        if not _hint and p.suffix == ".md" and str(path).replace("\\", "/").startswith("wiki/"):
            # No page here and none elsewhere, so this is a page that does not exist yet.
            # Observed: lookup_titles put a name in its CREATE group, and the agent called
            # read_file on it anyway before creating it — a whole round (~60s) spent
            # learning that a page it had just been told to create was not there. The
            # read-before-write rule is drilled hard enough that it gets applied to pages
            # that do not exist, so say plainly that it does not apply here.
            _hint = (" Nothing exists at that path, and nothing like it is filed elsewhere, "
                     "so there is nothing to read. If this is a page you were told to "
                     "CREATE, call create_file now — read_file is not a precondition for "
                     "creating a page, only for updating one.")
        return f"Error: not found: {path}.{_hint}"
    if not p.is_file():
        return f"Error: not a file: {path}"
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
        if p.stem in _WIKI_META_STEMS:
            return f"Error: {path} is a system-managed file and is not readable by the agent."
    except ValueError:
        pass
    if p.suffix.lower() == ".pdf":
        return _read_pdf(p)
    if p.suffix.lower() in _IMAGE_EXTS:
        return _read_image(p)
    text = p.read_text(encoding="utf-8", errors="replace")
    # If this raw file is just a URL stub and we already fetched it, return the cached content
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
        stripped = text.strip()
        _inbox_path_str = str(p.resolve().relative_to(REPO_ROOT.resolve()))
        _inbox_url = ""
        if stripped.startswith("http") and "\n" not in stripped:
            _inbox_url = stripped
        else:
            # Raw item with frontmatter — extract url: field
            import re as _re
            _m = _re.search(r'^url:\s*["\']?([^\s"\'\n]+)', text, _re.MULTILINE)
            if _m:
                _inbox_url = _m.group(1).strip()
        init_session(inbox_path=_inbox_path_str, inbox_url=_inbox_url)
        if stripped.startswith("http") and "\n" not in stripped:
            with _fetch_cache_lock:
                if stripped in _fetch_cache:
                    return _fetch_cache[stripped]
    except ValueError:
        pass
    _is_wiki = False
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
        limit = _RAW_READ_LIMIT
    except ValueError:
        try:
            p.resolve().relative_to(WIKI_DIR.resolve())
            limit = _WIKI_READ_LIMIT
            _is_wiki = True
        except ValueError:
            limit = _RAW_READ_LIMIT
    # Strip system-owned frontmatter fields the LLM has no use for.
    # sources: is intentionally kept — the LLM needs it to iterate source pages.
    text = _strip_system_fm_fields(text)

    # offset < 0 means the caller did not ask to page — the ordinary "read me this page"
    # call. Only that one gets the outline treatment for an over-limit wiki page; an
    # explicit offset (including 0) is a deliberate request to page through the text, which
    # the Regenerate Workflow needs in order to reach full read coverage for update_file.
    _paging = offset >= 0
    offset = max(offset, 0)

    total = len(text)
    if offset:
        text = text[offset:]
    if len(text) > limit:
        remaining = total - offset - limit
        covered_upto = offset + limit
        _shown = text[:limit]
        if _is_wiki and not _paging:
            # Paging through a large wiki page is the most expensive thing an ingest can do.
            # Nothing prunes the conversation, so every chunk pulled in here is re-sent on
            # every later round of the ingest — reading a 60K page costs that page several
            # times over before the run ends, and an ingest touching a dozen such pages goes
            # quadratic.
            #
            # So above the limit this does not return a chunk at all. It used to return the
            # first 20,000 chars and then tell the agent not to work from them — paying full
            # price, every round, for text the instruction disowned. What it returns instead
            # is the page's shape: frontmatter, every section name, and the opening of each
            # one. That is what the read is actually for — knowing what the page already
            # covers and where a new fact belongs — and it costs about a tenth as much.
            # read_section then returns the one section being edited, in full.
            #
            # Only the un-offset read does this. An explicit offset still pages, because the
            # Regenerate Workflow rewrites a whole page with update_file and needs full read
            # coverage to be reachable. (Raw sources page too: there is no section tool for
            # them, and the whole source has to be read to summarize it.)
            _full = _strip_system_fm_fields(p.read_text(encoding="utf-8", errors="replace"))
            _fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", _full, re.DOTALL)
            _fm, _body = (_fm_m.group(1), _full[_fm_m.end():]) if _fm_m else ("", _full)
            # Drop the page's own H1 title and the auto-generated Sources section — neither
            # is a section anything should be written to. Same exclusions as _read_section's
            # outline, and the title is matched against frontmatter rather than by heading
            # level, since some pages carry a real section at H1.
            _fm_t = _fm_title(_full)
            _skip = {"sources"} | ({_fm_t.lower()} if _fm_t else set())

            _outline = _page_outline(_body, _fm_t, preview=_OUTLINE_PREVIEW)
            # Two routes, and the outline has to name BOTH — because which one is right
            # depends on the job, and only the caller knows the job.
            #
            # This used to say "call read_section for the one you are changing", then "Do
            # NOT call read_file again with an offset", with the regenerate route appended
            # as an exception to that prohibition. Asked to reorganize a 28,401-char page,
            # the model read one section and tried to rewrite it 81% shorter — refused, as
            # it should be — then moved to the next section and did the same. It was never
            # going to work: consolidating a page moves material BETWEEN sections, so it
            # is not a per-section edit at all, and the dominant signal in the reply was
            # "don't read the rest".
            #
            # Worse, the asymmetry: a page OVER the rewrite threshold got an explicit note
            # telling it to use update_section, while a page under it — the case where the
            # regenerate would have worked — got silence. Same shape as the template
            # lesson: the informative branch fired on the failure case, so the quiet
            # failure was the common one. Both branches now state the route affirmatively.
            _rewritable = total <= output_budget_chars() // 2
            if _rewritable:
                _whole_page = (
                    "This page is small enough to rewrite in one call, so page through it "
                    "first and then send it whole: read_file(path, offset=0), then "
                    "read_file again with the offset each reply gives you until you reach "
                    "the end, then ONE update_file with the entire reorganized page. "
                    "update_file is refused until you have actually seen all of it.")
            else:
                _whole_page = (
                    "This page is too large to rewrite in one update_file call, so do it "
                    "section by section (LOBOTOMY.md 6b): read every section involved, "
                    "plan the whole move, write the DESTINATION first and confirm it, then "
                    "shrink the source with allow_shrink=true. Never shrink a section "
                    "before its material is safely in another one.")
            text = (
                f"{_fm}"
                f"[OUTLINE — this page is {total:,} chars, over the {limit:,}-char read limit, "
                f"so its sections are summarized rather than quoted. Each section below shows "
                f"its size and opening.\n\n"
                f"Two routes — pick by what you are doing:\n"
                f"1. CHANGING PARTICULAR SECTIONS, or folding in a new source: call "
                f"read_section(path, section) for each section you are changing — it returns "
                f"that section in full — then update_section. Do not read the rest of the "
                f"page: every chunk read stays in the conversation and is re-sent on every "
                f"later round.\n"
                f"2. REORGANIZING, CONSOLIDATING, DE-DUPLICATING or REGENERATING the whole "
                f"page: this moves material BETWEEN sections, so it cannot be done as a "
                f"series of independent section rewrites — update_section refuses a cut of "
                f"more than 40% precisely to stop that. {_whole_page}]\n\n"
                f"{_outline}\n")
            # Nothing was quoted, so nothing is credited as read. update_section will ask for
            # the section explicitly, which is the intended next step — better than a refusal
            # quietly doing that work as a side effect.
            _shown = ""
            covered_upto = 0
        else:
            text = _shown + f"\n\n[TRUNCATED — showing chars {offset}–{offset+limit} of {total} total. Call read_file with offset={offset+limit} to continue.]"
    else:
        covered_upto = total  # this call reached the end of the file, truncated or not
        _shown = text
        if offset:
            text = text + f"\n\n[END OF FILE — read chars {offset}–{total} of {total} total.]"
    # Say so in the log. The tool-result preview shows the first 200 chars and the
    # [TRUNCATED] marker is appended at the end, so a truncated read and a complete one
    # look identical there — which makes the read_section call that correctly follows a
    # truncated read look like the model forgetting it had already read the page.
    if covered_upto < total:
        if covered_upto == 0 and offset == 0:
            # The outline path quotes nothing, so the old "showed chars 0-0 of 43700"
            # described a truncation that did not happen. Say what was actually returned.
            log.info("read_file: %s is %d chars — returned a section outline instead of "
                     "text; read_section is the documented next step", path, total)
        else:
            log.info("read_file: %s truncated — showed chars %d-%d of %d; read_section is "
                     "the documented next step", path, offset, covered_upto, total)

    try:
        wiki_rel = str(p.resolve().relative_to(WIKI_DIR.resolve()))
        _note_route_taken(wiki_rel, "read_file")
        _ctx()._session_read_pages.add(wiki_rel)
        # Track the furthest point actually seen, not just "read at least once" — a page
        # over _WIKI_READ_LIMIT needs more than one read_file call to see it all, and
        # update_file must not accept a rewrite composed from a partial read: it replaces
        # the whole file, so anything past what was seen would be silently discarded.
        cov = _ctx()._session_read_coverage
        cov[wiki_rel] = max(cov.get(wiki_rel, 0), covered_upto)
        if covered_upto >= total:
            # Seen whole and current: any earlier write by this session is accounted for.
            _ctx()._session_stale_pages.discard(wiki_rel)
        # A page too large to read in one call still had *some* sections shown in full, and
        # update_section must credit those. Otherwise the agent is trapped: read_file
        # truncates and tells it to use update_section, and update_section then refuses
        # because "you had not read" a section it did in fact just read. Whole-page
        # coverage is the wrong test at this size — it can never be reached in one call.
        _ctx()._session_read_sections.update(
            (wiki_rel, h) for h in _sections_fully_shown(_shown, covered_upto >= total))
        # Whether a whole-page update_file is viable depends on the page's size against the
        # model's output budget, which the agent cannot see but we can. Rather than leave it
        # to guess — or hard-code a threshold — derive one from max_tokens: a rewrite must
        # fit alongside tool-call JSON and reasoning, so half the budget is the steer. (For
        # reference, a 37,893-char rewrite at 58% of the default budget was observed being
        # silently condensed; a 2,456-char one at 4% was fine.)
        # The outline branch above already states this as one of its two routes, and
        # saying it twice in one reply — once as "use update_section for each section you
        # are changing" — is how the consolidation route got drowned out to begin with.
        _budget_chars = output_budget_chars()
        if total > _budget_chars // 2 and "[OUTLINE" not in text:
            text += (
                f"\n\n[This page is {total} chars — too large to rewrite safely in one "
                f"update_file call. Use update_section(path, section, content) for each "
                f"section you are changing instead.]"
            )
    except (ValueError, NameError):
        pass
    return text


def _read_image(p) -> list:
    import base64, mimetypes
    mime = mimetypes.guess_type(str(p))[0] or "image/png"
    b64  = base64.b64encode(p.read_bytes()).decode()
    return [
        {"type": "text", "text": f"Image: {p.name}"},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
    ]


def _read_pdf(p) -> "str | list":
    import base64, shutil, subprocess, tempfile

    # 1. pypdf — pure Python, handles most text-layer PDFs
    try:
        import pypdf
        reader = pypdf.PdfReader(str(p))
        pages  = [page.extract_text() or "" for page in reader.pages]
        text   = "\n\n".join(pages).strip()
        if text:
            return text
    except ImportError:
        pass
    except Exception as e:
        log.debug("pypdf failed for %s: %s", p.name, e)

    # 2. pdftotext (poppler) — better text extraction for some PDFs
    if shutil.which("pdftotext"):
        try:
            result = subprocess.run(
                ["pdftotext", "-layout", str(p), "-"],
                capture_output=True, timeout=30,
            )
            text = result.stdout.decode("utf-8", errors="replace").strip()
            if text:
                return text
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("pdftotext failed for %s: %s", p.name, e)

    # 3. pdftoppm (poppler) — render pages as images for vision
    if shutil.which("pdftoppm"):
        try:
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(
                    ["pdftoppm", "-png", "-r", "150", "-l", "20", str(p),
                     f"{tmp}/page"],
                    capture_output=True, timeout=60, check=True,
                )
                png_files = sorted(Path(tmp).glob("page-*.png"))
                if not png_files:
                    png_files = sorted(Path(tmp).glob("page*.png"))
                if png_files:
                    blocks = [{"type": "text", "text":
                               f"PDF '{p.name}' rendered as images ({len(png_files)} page(s)):"}]
                    for i, png_path in enumerate(png_files[:20]):
                        b64 = base64.b64encode(png_path.read_bytes()).decode()
                        blocks.append({"type": "image_url",
                                       "image_url": {"url": f"data:image/png;base64,{b64}"}})
                    return blocks
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("pdftoppm failed for %s: %s", p.name, e)

    return (
        f"Could not extract text from '{p.name}'. "
        "Install poppler for full PDF support: pkg install poppler"
    )


def _strip_broken_wiki_links(content: str, page_path: Path) -> str:
    """Strip all internal wiki links from body text, keeping display text.
    External links (http/mailto/#) are preserved.
    The autolinker re-adds correct internal links after every write."""
    import re
    def _check(m):
        text, target = m.group(1), m.group(2)
        if target.startswith("http") or target.startswith("#") or target.startswith("mailto"):
            return m.group(0)
        return text  # drop all internal links — autolinker handles them
    return re.sub(r'\[([^\]]+)\]\(([^)]+)\)', _check, content)


_VALID_PAGE_TYPES = {"source", "entity", "concept", "synthesis"}
# Which `type:` a page's directory implies. The directory is the ground truth — every link
# to a page encodes it and `_resolve_page` searches by it — so `heal_pages` repairs the
# field from the directory and never the other way round. A file cannot be moved by a
# frontmatter fix, and the page would be unreachable if the directory were the wrong one.
_DIR_PAGE_TYPE = {"entities": "entity", "concepts": "concept",
                  "synthesis": "synthesis", "sources": "source"}
_SOURCES_SECTION_TYPES = {"entity", "concept", "synthesis"}

# Wrapping characters a tag can arrive in. Straight and curly quotes, and — the one that
# caused this — a markdown BACKTICK: the model renders a tag name as code, so it writes
# tags: ["justice-department", `law-enforcement`], which is not YAML quoting at all.
_TAG_WRAP = "\"'`“”‘’ \t"


def fm_scalar(raw: str) -> str:
    """One canonical reading of a quoted frontmatter scalar.

    Strips MATCHED wrapper pairs, one layer at a time, then unescapes. Matched pairs
    only, and that is the whole point: `.strip('"')` removes every quote at both ends, so
    the invalid line create_file used to write for a title containing a quote —

        title: "The "Big Lie""

    came back from _parse_title_fields as 'The "Big Lie' — truncated, one closing quote
    eaten — while the seven copies of the ["\\']? regex read 'The "Big Lie"'. Two readers,
    two different titles for one page, and the autolinker used the truncated one.

    Backticks are then removed outright rather than only as a pair. No frontmatter value
    legitimately contains one, the model writes them because it renders a name as code,
    and an UNMATCHED one (`Noah's Ark with no closer) is not a pair to strip.
    """
    v = str(raw).strip()
    while len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'`":
        v = v[1:-1].strip()
    v = v.replace("`", "")
    # Undo the escaping fm_quote applies. Ordering matters: \\" before \\\\, or an escaped
    # backslash followed by a quote unescapes into a quote that ends the value.
    return v.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\").strip()


def fm_quote(value: str) -> str:
    """Render a value as a double-quoted frontmatter scalar, escaped.

    create_file interpolated straight into '"{value}"' with no escaping, so any value
    carrying a double quote produced invalid YAML. Adding more quoting without this would
    have spread that, not fixed it.
    """
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def norm_tag(t: str) -> str:
    """The one canonical spelling of a tag, shared by every reader and every writer.

    Four places used to parse a tags: line and each stripped a different set of
    characters — create_file quoted on the way in, _collect_tags stripped `"` and `'`,
    serve.py's two tag views stripped only `"` — so a backticked tag was a different tag
    to each of them. That disagreement is what made the damage spread rather than sit
    still:

      1. update_file passed the model's tags: line through verbatim (type: is sanitized
         right beside it, tags: was not), so `law-enforcement` reached disk.
      2. _collect_tags did not strip backticks, so it entered the canonical tag list.
      3. orientation_message() hands that list to every later ingest as "Prefer tags from
         this list where appropriate".
      4. The model copied it verbatim onto the next page.

    So one page's markdown habit became the wiki's vocabulary, and repairing a page by
    hand could not stop it — every other page carrying the tag fed it back on the next
    round. Lowercased because the tags: schema already says "lowercase hyphenated" and
    two spellings of one tag split its tag page in the same way.
    """
    return str(t).strip().strip(_TAG_WRAP).strip().lower()


def parse_tags_line(line: str) -> list[str]:
    """Canonical tags from a raw `tags: [...]` frontmatter line, deduplicated in order."""
    # Only a leading "tags:" prefix is removed, never any colon — splitting on the first
    # colon would cut a tag that contains one, and this is called both with the whole
    # frontmatter line and with just its value.
    raw = re.sub(r"^\s*tags\s*:", "", line)
    out, seen = [], set()
    for part in raw.strip().strip("[]").split(","):
        tag = norm_tag(part)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def render_tags_line(tags) -> str:
    """The one way a tags: line is ever written."""
    if not isinstance(tags, list):
        tags = [tags]
    out, seen = [], set()
    for t in tags:
        if t is None:
            continue
        tag = norm_tag(t)
        if tag and tag not in seen:
            seen.add(tag)
            out.append(tag)
    return "tags: [" + ", ".join(f'"{t}"' for t in out) + "]"


def _inject_sources_section(content: str, page_path: Path) -> str:
    """Render a ## Sources section from frontmatter and append/replace it at the bottom.
    Only applies to entity, concept, and synthesis pages."""
    import re
    fm_match = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    if not fm_match:
        return content
    fm_text = fm_match.group(1)

    # Match only the leading identifier — tolerate trailing junk the LLM may append.
    type_m = re.search(r"^type:\s*([A-Za-z][A-Za-z0-9_-]*)", fm_text, re.MULTILINE)
    if not type_m:
        return content
    pg_type = type_m.group(1)

    # Source pages get a simple ## Sources with URL and raw file link
    if pg_type == "source":
        body = content[len(fm_text):]
        body = re.sub(r"\n*^#{1,6} Sources\b.*", "", body, flags=re.DOTALL | re.MULTILINE).rstrip()
        url_m = re.search(r'^url:\s*["\']?([^"\'\n]+)["\']?', fm_text, re.MULTILINE)
        raw_m = re.search(r'^raw_source:\s*["\']?([^"\'\n]+)["\']?', fm_text, re.MULTILINE)
        lines = []
        if url_m or raw_m:
            lines.append("\n\n## Sources\n")
            if url_m:
                u = url_m.group(1).strip()
                lines.append(f"- **URL**: [{u}]({u})")
            if raw_m:
                raw_rel = raw_m.group(1).strip()
                up_count = len(page_path.relative_to(WIKI_DIR).parts)
                prefix = "../" * up_count
                lines.append(f"- **Raw**: [{raw_rel}]({prefix}{raw_rel})")
        return fm_text + body + ("\n".join(lines) + "\n" if lines else "\n")

    if pg_type not in _SOURCES_SECTION_TYPES:
        return content

    src_m = re.search(r"^sources:\s*\[([^\]]*)\]", fm_text, re.MULTILINE)
    source_paths = []
    if src_m and src_m.group(1).strip():
        for s in src_m.group(1).split(","):
            s = s.strip().strip('"').strip("'")
            if s:
                # Paths are wiki-root-relative per AGENT.md convention.
                # Fall back to page-relative resolution for legacy entries.
                wiki_root_candidate = WIKI_DIR / s
                if wiki_root_candidate.exists():
                    source_paths.append(s)
                else:
                    resolved = (page_path.parent / s).resolve()
                    found = False
                    try:
                        rel = str(resolved.relative_to(WIKI_DIR.resolve()))
                        if (WIKI_DIR / rel).exists():
                            s = rel
                            found = True
                    except ValueError:
                        pass
                    if not found:
                        # LLM may prefix with wrong subdir — search by basename.
                        # Check the four content subdirectories directly instead of
                        # rglob-ing the whole of wiki/. rglob descends into .history/,
                        # which holds up to _HISTORY_KEEP revisions of every page — a few
                        # hundred thousand files on a mature wiki — and this runs once per
                        # unresolved source on every single write.
                        basename = Path(s).name
                        matches = [WIKI_DIR / sd / basename
                                   for sd in ("sources", "entities", "concepts", "synthesis")
                                   if (WIKI_DIR / sd / basename).exists()]
                        if len(matches) == 1:
                            s = str(matches[0].relative_to(WIKI_DIR))
                    source_paths.append(s)

    # Strip existing ## Sources section (assumed to be at end of file)
    body = content[len(fm_text):]
    body = re.sub(r"\n*^#{1,6} Sources\b.*", "", body, flags=re.DOTALL | re.MULTILINE).rstrip()

    if not source_paths:
        return fm_text + body + "\n"

    # Compute path prefix relative to this page's directory
    up_count = len(page_path.parent.relative_to(WIKI_DIR).parts)
    prefix = "../" * up_count

    lines = ["\n\n## Sources\n"]
    for sp in source_paths:
        src_file = WIKI_DIR / sp
        title = sp
        suffix = ""
        if src_file.exists():
            src_text = src_file.read_text(encoding="utf-8", errors="replace")
            tm = re.match(r"^---\s*\n(.*?)\n---", src_text, re.DOTALL)
            if tm:
                url = None
                for line in tm.group(1).splitlines():
                    if line.startswith("title:"):
                        title = line.split(":", 1)[1].strip().strip('"')
                    elif line.startswith("url:"):
                        url = line.split(":", 1)[1].strip().strip('"').strip("'")
                suffix = ""  # no external links on entity/concept pages
        lines.append(f"- [{title}]({prefix}{sp}){suffix}")

    return fm_text + body + "\n".join(lines) + "\n"


HISTORY_DIR = WIKI_DIR / ".history"
_HISTORY_KEEP = 50  # revisions per page


# Generated and append-only pages. Every write path already refuses these by name, and
# _snapshot_version skips them — so a write here is one of the few in this file that
# CANNOT be reverted. They are excluded from the link-repointing passes for two different
# reasons, and the log's is the serious one:
#
#   index.md  (root and per-subdirectory) is regenerated by _rebuild_index, so repointing
#             it is undone within the hour — merge_page rebuilds it seconds later itself.
#   log.md    is the audit trail. Repointing a link in it rewrites what the log SAYS
#             happened: the entry recording that an ingest created
#             new-york-university-langone-health.md would come to claim it created
#             nyu-langone-health.md, which it never did. A record edited to agree with
#             the present is not a record. The dead link is the true statement.
#
# wiki_pages() still yields them, because lint and search legitimately read them. This is
# for passes that WRITE.
_GENERATED_PAGES = ("index.md", "log.md")


def is_generated_page(f: "Path") -> bool:
    """True for a page no link-rewriting pass may edit. See _GENERATED_PAGES."""
    return f.name in _GENERATED_PAGES


def wiki_pages(root: "Path | None" = None):
    """Yield every real wiki page under `root`, skipping wiki/.history/.

    `root` defaults to WIKI_DIR, resolved at CALL time rather than as a default argument
    value. A `root: Path = WIKI_DIR` default is bound once at import, so every caller that
    omitted it scanned whatever WIKI_DIR pointed at then — silently the real wiki, even in
    a harness that had rebound the module global to a throwaway one. That is not a test-only
    concern: it made the scanning tools appear to work while reporting on the wrong tree.

    A plain `root.rglob("*.md")` also walks the saved-revision copies under .history/ —
    they are not live pages, so lint, search, tagging, and repair passes must not touch
    them: a broken link or missing frontmatter in an old revision is expected (it's a
    snapshot of the page as it was), and rewriting a revision's content defeats the point
    of keeping it as a record of what the page used to say.
    """
    root = root if root is not None else WIKI_DIR
    for f in sorted(root.rglob("*.md")):
        try:
            f.relative_to(HISTORY_DIR)
        except ValueError:
            yield f


_REASON_RE = re.compile(r"[^a-z0-9-]+")
# Words for the history view's change counts. Apostrophes and hyphens stay inside a word
# so "Carney's" and "post-war" count once each rather than two or three times.
_re_words = re.compile(r"[\w'\u2019-]+")


def _parse_revision_stem(stem: str) -> "tuple[str, str, str, str]":
    """(timestamp, reason, source-slug, tool) from a revision filename's stem.

    Four shapes exist on disk and all four must parse: bare `<ts>` from before reasons
    were recorded, `<ts>__<reason>`, `<ts>__<reason>__<source>`, and
    `<ts>__<reason>__<source-or-dash>__<tool>`.
    """
    def _slot(i):
        v = parts[i] if len(parts) > i else ""
        return "" if v == "-" else v          # "-" is the empty-slot placeholder
    parts = stem.split("__")
    return (parts[0], _slot(1), _slot(2), _slot(3))


def page_history(p: Path) -> "list[dict]":
    """Every version of a page, newest first, each labelled with what created it.

    A row is a VERSION, not a change — which is what the Compare button already assumes,
    since it diffs that version's content against the page as it stands now. Getting this
    backwards is a real trap, because of how the snapshots are stored: revision file R_i
    holds the content as it was BEFORE the write at time T_i. So R_i's content is not
    something that happened at T_i; it is what the write at T_{i-1} PRODUCED, and the
    reason stamped on R_i describes the write that destroyed it.

        R_i.stem   →  when the content of R_i was replaced, and why
        R_i bytes  →  the version the PREVIOUS write produced

    Attaching R_i's reason to R_i's content therefore labels a version with the cause of
    its own deletion. Shifting by one is the whole of this function: each version takes
    its timestamp and reason from the revision BELOW it, and the newest write's reason
    lands on the current page, which is what it actually produced.

    Returns, newest first: current (bool), id (None for the current page), when, why,
    added, removed, size.

    **The bottom row is one of two different things, and calling both of them "Earliest
    kept version — origin unknown" was wrong.** Reported from a page one day old: the user
    knew perfectly well that row was the creation, and the view said nothing records what
    produced it. That is only true once pruning has thrown older revisions away. Below
    `_HISTORY_KEEP` nothing has ever been pruned, so the oldest stored revision IS the
    content the page was created with — and the page says when, in its own `created:`
    frontmatter, read from THAT revision's text rather than from the live page so a row
    cannot be dated by a later edit.

    It can usually say what made it, too, which looks like a guess and is not. A brand-new
    page leaves no revision for its own creation — `_snapshot_version` copies the content
    being replaced, and there is none — so the first revision on disk is the one taken by
    the autolink pass that runs immediately after `create_file`, inside the same call and
    stamped with it. When that revision's tool is `create_file`, the write that destroyed
    the original content was part of the call that wrote it, so its source and reason
    describe the creation as well.

    Both tests must hold, and `pruned` is the conservative half: `_HISTORY_KEEP` could have
    been raised after a page was pruned at a lower cap, and then a count below it would
    claim an original that is not one. Nothing on disk can distinguish that, which is why
    the claim is only ever made where the count is unambiguous.

    Lives here rather than in serve.py so it is reachable without flask, which is the only
    reason the history view has any test at all.
    """
    import difflib as _difflib
    d = HISTORY_DIR / p.resolve().relative_to(WIKI_DIR.resolve())
    revs = []
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        stem, why, src, tool = _parse_revision_stem(f.stem)
        try:
            when = datetime.datetime.strptime(stem, "%Y%m%dT%H%M%S%f")
        except ValueError:
            continue            # not one of ours; leave it alone rather than guess
        revs.append({"path": f, "id": f.stem, "when": when, "why": why, "source": src,
                     # The stem carries the sanitized name ("update-file"); _TOOL_LABELS
                     # is keyed by the tool's real name, which is what the dispatcher
                     # checks against. Convert back rather than keeping two spellings.
                     "tool": _TOOL_LABELS.get(tool.replace("-", "_"),
                                              tool.replace("-", " ") if tool else ""),
                     "text": f.read_text(encoding="utf-8", errors="replace")})

    # **The page may be GONE, and that is the case this view matters most in.** A merge
    # deletes the loser and snapshots its final content first, and `/api/mcp/curate/merge`
    # advertises `/wiki/<loser>/history` as where that content lives — so reading the live
    # page unconditionally made the one history that cannot be recovered any other way the
    # one history that 404'd. A deleted page is the empty current version: the newest
    # revision holds what it last said, stamped with the write that removed it.
    _live = p.is_file()
    current_text = p.read_text(encoding="utf-8", errors="replace") if _live else ""
    if not _live and not revs:
        return []        # no file and nothing recorded: there is no page to report on

    def _line_sections(text: str) -> list:
        """Section name in force at each line, None inside frontmatter and the lead.

        The H1 is deliberately not a section (see _page_section_names), so a change to the
        title line reports no section rather than the page's own name.
        """
        out, cur, in_fm, fm_done = [], None, False, False
        for i, line in enumerate(text.splitlines()):
            if i == 0 and line.strip() == "---":
                in_fm = True
                out.append(None)
                continue
            if in_fm and not fm_done:
                if line.strip() == "---":
                    fm_done = True
                out.append(None)
                continue
            m = re.match(r"^#{2,6}[ \t]*(\S.*?)[ \t]*$", line)
            if m:
                cur = m.group(1).strip()
            out.append(cur)
        return out

    def _changed_sections(before: str, after: str, limit: int = 0) -> list:
        """Which sections a write touched, in the order they appear.

        Derived from the same diff that produces the +/- counts, so it costs one extra
        pass and — the point — works on every revision already on disk. Storing it at
        write time would only have described writes made after the feature shipped.

        Frontmatter is excluded: `updated:` changes on every single write, so reporting it
        would put the same useless word on every row.

        **Returns ALL of them; `limit` defaults to off.** It used to truncate to four
        silently, and the template joined whatever it was handed with no overflow marker,
        so a row reading "Definition · Applications · Infrastructure · Current Debates"
        meant "at least four, here are the first four" while looking like a complete list.
        On the write that took a page from 28,401 to 13,564 bytes — −2,461 words — that is
        the difference between four sections edited and a dozen deleted, and the row was
        least trustworthy exactly where it mattered most. The cap belongs in the view,
        which can say "+8 more"; a function that returns data should return the data.
        """
        b_map, a_map = _line_sections(before), _line_sections(after)
        names, seen = [], set()
        bl = al = 0
        for line in _difflib.unified_diff(before.splitlines(), after.splitlines(),
                                          n=0, lineterm=""):
            if line.startswith("@@"):
                m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
                if m:
                    bl, al = int(m.group(1)), int(m.group(2))
                continue
            if line.startswith(("+++", "---")):
                continue
            if line.startswith("+"):
                nm = a_map[al - 1] if 0 < al <= len(a_map) else None
                al += 1
            elif line.startswith("-"):
                nm = b_map[bl - 1] if 0 < bl <= len(b_map) else None
                bl += 1
            else:
                bl += 1
                al += 1
                continue
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)
        return names[:limit] if limit else names

    def _delta(before: str, after: str) -> "tuple[int, int]":
        """Words added and removed — not lines.

        Wiki pages are written with unwrapped lines, so one paragraph is one line. A
        whole paragraph rewritten reported "+1 -1", and a regenerate that replaced most of
        the page looked indistinguishable from a typo fix. Counting words is what a reader
        means by "how much changed" in prose, and it is why the numbers on old rows will
        look very different from what they said before.
        """
        b = _re_words.findall(before)
        a = _re_words.findall(after)
        sm = _difflib.SequenceMatcher(None, b, a, autojunk=False)
        added = removed = 0
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op in ("replace", "delete"):
                removed += i2 - i1
            if op in ("replace", "insert"):
                added += j2 - j1
        return added, removed

    # Is the oldest stored revision the page's original content, or merely the oldest one
    # that survived pruning? _snapshot_version prunes down TO _HISTORY_KEEP, so a count
    # below it means nothing was ever dropped.
    pruned = len(revs) >= _HISTORY_KEEP
    born = ""
    if not pruned:
        # From the oldest revision's OWN text, not the live page, so the row cannot be
        # dated by an edit made later. With no revisions at all the live page is the
        # original, so it is the right text to read.
        _m = re.search(r"^created:[ \t]*(\S+)",
                       revs[0]["text"] if revs else current_text, re.MULTILINE)
        born = fm_scalar(_m.group(1)) if _m else ""

    # The current page, created by the most recent recorded write.
    rows = []
    if revs:
        a, r = _delta(revs[-1]["text"], current_text)
        rows.append({"current": True, "id": None,
                     "when": revs[-1]["when"].strftime("%Y-%m-%d %H:%M:%S"),
                     "why": revs[-1]["why"], "source": revs[-1]["source"],
                     "tool": revs[-1]["tool"],
                     "added": a, "removed": r,
                     "sections": _changed_sections(revs[-1]["text"], current_text),
                     "size": len(current_text.encode("utf-8")),
                     "deleted": not _live})
    else:
        # No revisions at all: the page has been written exactly once and never changed
        # since — a created page whose autolink pass found nothing to link is the common
        # way to get here. It is the current version AND the original, and the row said
        # nothing whatever: no date, no origin. The date it can honestly give is the
        # page's own `created:`; what wrote it was never recorded.
        rows.append({"current": True, "id": None, "when": born, "why": "", "source": "",
                     "tool": "",
                     "added": 0, "removed": 0, "sections": [],
                     "size": len(current_text.encode("utf-8")),
                     "original": bool(born)})
    # The first revision of a newly created page is the snapshot its OWN autolink pass
    # took, so when it is stamped create_file its source and reason describe the creation.
    _by_create = bool(born) and bool(revs) and revs[0]["tool"] == _TOOL_LABELS["create_file"]

    # Each stored version, labelled by the write that produced it — the revision below it.
    for i in range(len(revs) - 1, -1, -1):
        maker = revs[i - 1] if i > 0 else None
        a, r = _delta(maker["text"], revs[i]["text"]) if maker else (0, 0)
        _orig = maker is None and bool(born)
        rows.append({"current": False, "id": revs[i]["id"],
                     "when": (maker["when"].strftime("%Y-%m-%d %H:%M:%S") if maker
                              else born),
                     "why": maker["why"] if maker else (revs[0]["why"] if _by_create
                                                        else ""),
                     "source": maker["source"] if maker else (revs[0]["source"]
                                                              if _by_create else ""),
                     "tool": maker["tool"] if maker else (revs[0]["tool"] if _by_create
                                                          else ""),
                     "added": a, "removed": r,
                     "sections": (_changed_sections(maker["text"], revs[i]["text"])
                                  if maker else []),
                     "size": revs[i]["path"].stat().st_size,
                     # Two different bottom rows: the page's first version, or the oldest
                     # one that survived pruning with nothing recording what made it.
                     "earliest": maker is None and not _orig,
                     "original": _orig})
    return rows


def set_write_reason(reason: str) -> None:
    """Record what is causing the writes that follow, for the page history view.

    A revision file holds the content as it was BEFORE a write, stamped with the time of
    that write — so "what changed the page at 14:03" is knowable, and until now the answer
    was never recorded. An ingest, a hand edit, a relink sweep and a revert all produced
    identical-looking entries.

    Set on the thread doing the writing, so it covers everything a request or a job does
    without every call site passing it down. Stored on the same thread-local as the
    session context, and cleared by init_session() along with everything else — a stale
    reason mislabels the next job's history, which is worse than no label.
    """
    _tl._write_reason = _REASON_RE.sub("-", (reason or "").strip().lower())[:24].strip("-")


def get_write_reason() -> str:
    return getattr(_tl, "_write_reason", "")


# Which TOOL performed the write, as distinct from why the session was writing at all.
# "ingest" says a source was being folded in; it does not say whether that was a
# whole-page regenerate or a one-section edit, and those are very different events to find
# in a history list. The tools set it themselves, so nothing has to be remembered.
_TOOL_LABELS = {
    "update_file": "rewrite",        # the Regenerate Workflow — the whole page, replaced
    "create_file": "created",
    "update_section": "section",
    "append_section": "appended",
    "replace_text": "edit",
    "add_timeline_entry": "timeline",
}


def set_write_tool(tool: str) -> None:
    # 24, not 16: the sanitizer turns "_" into "-", and "add-timeline-entry" is 18. The
    # first version truncated it to "add-timeline-ent", which then matched no label and
    # rendered as a mangled pill.
    _tl._write_tool = _REASON_RE.sub("-", (tool or "").strip().lower())[:24].strip("-")


def get_write_tool() -> str:
    return getattr(_tl, "_write_tool", "")


@contextlib.contextmanager
def write_tool(tool: str):
    """Scope the writing tool's name to one block, restoring whatever was set before.

    Nested deliberately: _create_file's autolink pass writes again through _autolink_now,
    and that write belongs to create_file, not to whatever ran before it.
    """
    prev = get_write_tool()
    set_write_tool(tool)
    try:
        yield
    finally:
        set_write_tool(prev)


def _call_tool(fn_name: str, fn, args: dict):
    """Dispatch one tool call, tagging every write it makes with the tool's name.

    Both agent loops go through here. When each had its own copy of this, one was wrapped
    and the other was not — so which loop served the request decided whether the history
    row could say what wrote the page. One dispatcher, one place to get it wrong.

    The scope covers the whole call, not just the tool's own write, because the
    _autolink_now that follows is part of that tool's work and belongs to it in history.
    """
    with write_tool(fn_name if fn_name in _TOOL_LABELS else ""):
        return fn(args) if fn else f"Unknown tool: {fn_name}"


@contextlib.contextmanager
def write_reason(reason: str):
    """Scope a reason to one block, restoring whatever was set before."""
    prev = get_write_reason()
    set_write_reason(reason)
    try:
        yield
    finally:
        set_write_reason(prev)


def _snapshot_version(p: Path, new_content: str) -> None:
    """Save the CURRENT on-disk content of a wiki page before it is overwritten.

    Every data-loss bug this system has had — a rewrite condensed to fit the output
    budget, a truncated read written back, frontmatter dropped by a bad insertion anchor —
    was silent and unrecoverable at the time it happened. This is the backstop that makes
    them recoverable regardless of whether the guard that should have caught them works.

    Full copies rather than diffs: pages are a few KB, edits per page are in the dozens, so
    the storage is trivial and a revert is just reading a file back — no replay logic to
    get subtly wrong. Deliberately no git: the app's dependencies are flask and markdown,
    and this needs no more than the standard library.

    Never raises. A failure to record history must not fail the write it is protecting.
    """
    try:
        if not p.exists():
            return  # nothing to preserve; creation is its own baseline
        try:
            rel = p.resolve().relative_to(WIKI_DIR.resolve())
        except ValueError:
            return  # _atomic_write also handles raw/index.md — history is wiki-only
        if rel.parts and rel.parts[0].startswith("."):
            return  # operational state (.history, .jobs, .user.json) is not content
        # Append-only and generated files gain nothing from versioning and cost a great
        # deal. log.md only ever grows by one entry, so each stored revision is a near-copy
        # of the last — at a few MB and 50 revisions that is hundreds of MB for one file.
        # index.md is rebuilt from the pages themselves, so a snapshot is derivable.
        if p.name == "index.md" or rel.as_posix() == "log.md":
            return

        # A single ingest can write the same page several times — an update_section call
        # per source folded in, then _autolink and _inject_sources_section each rewriting
        # it again in post-processing. Snapshotting every one of those creates revisions
        # nobody wants: e.g. the state exactly between a section rewrite and the autolink
        # pass that immediately follows it, with every link in that section stripped to
        # plain text — that reads as data loss on inspection even though the very next
        # write restores it. What's actually useful is the page as it was before THIS
        # SESSION touched it at all, once, so a diff always compares two real, finished
        # states. Later writes to the same page in the same session skip the snapshot.
        rel_posix = rel.as_posix()
        _snapshotted = _ctx()._session_snapshotted
        if rel_posix in _snapshotted:
            return
        old = p.read_text(encoding="utf-8", errors="replace")
        if old == new_content:
            return  # nothing changed — do not record a revision for a no-op write
        _snapshotted.add(rel_posix)

        d = HISTORY_DIR / rel
        _mkdir_inheriting(d)
        # Microsecond resolution so filenames sort chronologically as plain strings, which
        # is what both the history view and the pruning below rely on. A collision-counter
        # suffix was tried and is wrong: once pruning deletes the low numbers, the next
        # write refills the gap and a brand-new revision gets an old-sorting name.
        # Stepping the timestamp forward on collision keeps every name uniform, unique,
        # and monotonic.
        # The reason goes AFTER the fixed-width timestamp, so lexical order is still
        # chronological — which the history view and the pruning below both depend on.
        now = datetime.datetime.now()
        _why = get_write_reason()
        # An ingest also records WHICH source it was ingesting, as a third "__" part. The
        # session already knows — _current_source_page is set the moment the source page
        # is established — so nothing new has to be tracked, and the history view can say
        # "ingest · from Mark Carney interview" instead of just "ingest" thirty times.
        # Old filenames have one or two parts and still parse; only writes from here on
        # carry a source, which is exactly why the CHANGED SECTIONS on each row are
        # derived from the diff instead of stored: those work on the history already on
        # disk, this one cannot.
        _src = ""
        if _why == "ingest":
            try:
                _rel = _ctx()._current_source_page or ""
            except Exception:
                _rel = ""
            if _rel.startswith("sources/"):
                # 120, not 72. A reading-list capture slugs to things like
                # "https-www-nytimes-com-2026-09-23-world-canada-mark-carney-calls-trump-
                # tariffs-a-rupture" — 87 characters — and a truncated slug names no file,
                # so the history row silently lost its link and rendered as plain text.
                # The whole filename still fits well inside any filesystem limit:
                # 20 (timestamp) + 24 (reason) + 120 + 24 (tool) + separators is under 200.
                _src = _REASON_RE.sub("-", Path(_rel).stem.lower())[:120].strip("-")
        _tool = get_write_tool()
        # Fixed positions: a slot that is empty but has a filled slot AFTER it must still
        # be written, or everything shifts left. The first version only placeheld the
        # source, so a write with a tool and no reason produced "__-__update-file" and
        # parsed as reason="-", source="update-file", tool="". "-" cannot be mistaken for
        # a real value, since the sanitizer strips leading and trailing hyphens.
        _suffix = ""
        if _why or _src or _tool:
            _suffix += f"__{_why or '-'}"
        if _src or _tool:
            _suffix += f"__{_src or '-'}"
        if _tool:
            _suffix += f"__{_tool}"
        dest = d / f"{now.strftime('%Y%m%dT%H%M%S%f')}{_suffix}.md"
        while dest.exists():
            now += datetime.timedelta(microseconds=1)
            dest = d / f"{now.strftime('%Y%m%dT%H%M%S%f')}{_suffix}.md"
        dest.write_text(old, encoding="utf-8")
        _inherit_owner(dest)

        # Keep the most recent _HISTORY_KEEP revisions. Unbounded growth on a page the
        # agent rewrites on every ingest would otherwise be the one real cost here.
        revs = sorted(d.glob("*.md"))
        for stale in revs[:-_HISTORY_KEEP]:
            try:
                stale.unlink()
            except OSError:
                pass
    except Exception as e:
        log.warning("history: could not snapshot %s: %s", p, e)


def _inherit_owner(p: Path) -> None:
    """Give a path just created by root the owner of its parent directory.

    The maintenance CLIs are usually run by hand as root while the server runs as another
    user (www). Anything root creates would otherwise be root-owned inside a tree the
    server has to keep writing, and the server would start failing with EACCES on files it
    created itself the day before. No-op when not root, which is the normal case.
    """
    if os.name != "posix" or os.geteuid() != 0:
        return
    try:
        st = p.parent.stat()
        os.chown(p, st.st_uid, st.st_gid)
    except OSError:
        pass


def _mkdir_inheriting(d: Path) -> None:
    """mkdir -p, giving every level it creates the owner of the tree above it.

    mkdir(parents=True) can create several levels at once, and a level created by root is
    root-owned inside a tree the server has to keep writing — it then fails with EACCES on
    a directory it will never be able to fix itself. Note which levels are missing first,
    create them, then correct them shallowest-first so each reads an already-corrected
    parent. No-op when not running as root, which is the normal case.
    """
    missing, probe = [], d
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    d.mkdir(parents=True, exist_ok=True)
    for new in reversed(missing):
        _inherit_owner(new)


#: One lock per page, so a read-modify-write can be made atomic against another thread's.
#: Keyed by resolved path string; `_write_locks_lock` guards the dict itself.
_write_locks: dict = {}
_write_locks_lock = threading.Lock()


def _page_write_lock(p: Path) -> threading.Lock:
    """The lock for one page. Created on demand and never removed — a page's lock is ~100
    bytes against a wiki of 22,000, and popping one risks two threads holding two different
    locks for the same file, which is no lock at all."""
    try:
        key = str(p.resolve())
    except OSError:
        key = str(p)
    with _write_locks_lock:
        lk = _write_locks.get(key)
        if lk is None:
            lk = _write_locks[key] = threading.Lock()
        return lk


class StaleWriteError(Exception):
    """A compare-and-swap write was refused: the file changed since it was read."""


def _atomic_write(p: Path, content: str, expect: str = None) -> None:
    """Write content to p atomically: write to a sibling .tmp file, then rename.

    The replacement inherits the original file's owner and mode. mkstemp deliberately
    creates its file 0600 owned by the caller, and os.replace carries that onto the target
    — so without this, one `sudo python3 tools/relink.py` re-owns every page it touches to
    root:wheel 0600 and the server can no longer read or write its own wiki.

    **`expect` is a compare-and-swap, and it exists because every writer here is a
    read-modify-write of the WHOLE page.** Pass the exact text the new content was built
    from and the write is refused with `StaleWriteError` if the file no longer says that —
    so a caller that spent ninety seconds computing a new version of a page cannot lay its
    stale copy over an edit that landed meanwhile. The comparison and the rename happen
    under this page's lock, so they cannot be separated by another thread; without the
    lock a CAS would only narrow the window rather than close it.

    Omitting `expect` is the old behaviour, last-write-wins, and is right for a writer
    that is not rebuilding the page from an earlier read of it — a revert, a create, a
    frontmatter-only field edit that re-reads immediately before writing.
    """
    global _title_map_cache
    with _page_write_lock(p):
        if expect is not None:
            _now = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
            if _now != expect:
                raise StaleWriteError(
                    f"{p.name} changed on disk since it was read "
                    f"({len(expect)} chars then, {len(_now)} now) — refusing to overwrite "
                    f"it with a version built from the older text")
        _atomic_write_locked(p, content)


def _atomic_write_locked(p: Path, content: str) -> None:
    """`_atomic_write`'s body, with this page's lock already held."""
    global _title_map_cache
    _snapshot_version(p, content)
    # Capture pre-write state to decide below whether the title map cache actually needs
    # to be thrown away. Reading one small file is cheap; rebuilding + re-linking against
    # the whole corpus is not (~20s at a few thousand pages), and most writes to wiki/ —
    # notably the autolinker's own writes, which only ever touch body text — never change
    # title/aliases/no_autolink at all.
    _existed = p.exists()
    _old_fields = _parse_title_fields(p.read_text(encoding="utf-8", errors="replace")) if _existed else None
    try:
        _old_mtime = p.stat().st_mtime if _existed else 0.0
    except OSError:
        _old_mtime = 0.0

    _old_stat = None
    if _existed:
        try:
            _old_stat = p.stat()
        except OSError:
            pass

    _mkdir_inheriting(p.parent)
    fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.", suffix=".tmp")
    try:
        # errors="replace": pasted text can carry a lone UTF-16 surrogate (a half emoji from
        # a truncated copy). JSON allows it, utf-8 refuses it, and the 500 that followed
        # took the whole story with it. One '?' in place of a character that was already
        # garbage beats losing the save, and this is the chokepoint every writer shares.
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
            f.write(content)
        # Carry the original's identity onto the replacement, before it becomes the file.
        if _old_stat is not None:
            try:
                os.chmod(tmp_path, _old_stat.st_mode & 0o7777)
            except OSError:
                pass
            try:
                os.chown(tmp_path, _old_stat.st_uid, _old_stat.st_gid)
            except (OSError, AttributeError):
                pass  # not root, or not POSIX — same-user write, nothing to preserve
        else:
            try:
                os.chmod(tmp_path, 0o644)  # a new page, not the 0600 mkstemp hands out
            except OSError:
                pass
            _inherit_owner(Path(tmp_path))
        os.replace(tmp_path, p)
        try:
            p.resolve().relative_to(WIKI_DIR.resolve())
        except ValueError:
            return  # not a wiki page — title map is unaffected either way
        # Which source introduced each new sentence, recorded here rather than in
        # _snapshot_version because that one is handed the content being DESTROYED and this
        # needs the content being written. Ingest writes only: a relink, a heal or a hand
        # edit introduces no new claim from any source, and attributing reworded text to
        # whoever last touched the page would be a confident lie.
        if get_write_reason() == "ingest":
            try:
                _rel = _ctx()._current_source_page or ""
            except Exception:
                _rel = ""
            if _rel.startswith("sources/"):
                _record_provenance(p, content, Path(_rel).stem)
        if not _existed:
            _title_map_cache = None  # a new page always needs to enter the map
            return
        _new_fields = _parse_title_fields(content)
        if _new_fields != _old_fields:
            _title_map_cache = None
        elif _title_map_cache is not None:
            _key = str(p.resolve())
            if _old_mtime > _title_map_built_at and _vetted_mtimes.get(_key) != _old_mtime:
                # The file was ALREADY newer than the cache before this write, and not by
                # our doing — some unvetted path touched it, and the "no title change"
                # comparison above was made against that untrusted state, not against what
                # the cache holds. Vouching now would launder the bypass. Invalidate.
                _title_map_cache = None
            else:
                # This write is vetted (title fields unchanged) and the file was clean
                # before it — but its mtime just advanced, and the backstop staleness check
                # in _build_title_map() only looks at raw mtimes. Record THIS file's new
                # mtime as vetted so the backstop exempts exactly this write and nothing
                # else. (An earlier version bumped the global _title_map_built_at watermark
                # here instead — that silently vouched for every file in the corpus,
                # masking genuine bypass writes from other processes for as long as any
                # safe write kept landing, e.g. the log.md prepend on nearly every turn.)
                try:
                    _vetted_mtimes[_key] = p.stat().st_mtime
                except OSError:
                    pass
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _merge_sources_field(content: str, p: Path) -> str:
    """Set sources: to everything already on disk plus this session's source page.

    The LLM must never be able to shrink this list, so the on-disk value is authoritative
    and whatever it supplied is discarded. Shared by _update_file and _append_section so
    both record provenance identically — _post_process_session patches this again at
    done(), but a write that never reaches done() should still be attributed.
    """
    existing: list[str] = []
    if p.exists():
        disk_m = re.search(r"^sources:\s*\[([^\]]*)\]",
                           p.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
        if disk_m and disk_m.group(1).strip():
            for s in disk_m.group(1).split(","):
                s = s.strip().strip('"').strip("'")
                if s and s not in existing:
                    existing.append(s)
    cur = _ctx()._current_source_page
    if cur and cur not in existing:
        existing.append(cur)
    merged = ", ".join(f'"{s}"' for s in existing)
    return _set_fm_field(content, "sources", f"sources: [{merged}]")


def _update_file(path: str, content: str, allow_shrink: bool = False) -> str:
    if not path:
        return ("Error: update_file requires a 'path' argument, e.g. "
                "{\"path\": \"wiki/entities/foo.md\", \"content\": \"...\"}. Resend the call.")
    if not content:
        return (f"Error: update_file requires a 'content' argument holding the complete new "
                f"file content for {path}. Resend the call.")
    p = REPO_ROOT / path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return (
            f"Error: write refused — only wiki/ is writable. "
            f"raw/ is immutable. Got: {path}"
        )
    if p.resolve() == (WIKI_DIR / "log.md").resolve():
        return "Error: update_file refused on wiki/log.md — this file is managed automatically."
    if p.resolve() == (WIKI_DIR / "index.md").resolve():
        return "Error: update_file refused on wiki/index.md — it is auto-generated; use rebuild_index if needed."
    if not p.exists():
        return (f"Error: update_file refused — {path} does not exist."
                f"{_elsewhere_hint(p) or ' Use create_file to create new pages.'}")

    # Sources pages are immutable after creation — each ingestion creates a new source page.
    try:
        p.resolve().relative_to((WIKI_DIR / "sources").resolve())
        return (
            f"Error: update_file refused — wiki/sources/ pages are immutable. "
            f"Source pages represent a snapshot of a raw source; do not modify them after creation. "
            f"If you need to add information, create a new source page or update the relevant entity/concept pages."
        )
    except ValueError:
        pass

    assert p.exists(), f"update_file invariant violated: {path} must exist"

    # Enforce read-before-update: the LLM must have read this file this session.
    import re as _re
    try:
        _wiki_rel_check = str(p.resolve().relative_to(WIKI_DIR.resolve()))
        if _wiki_rel_check not in _ctx()._session_read_pages:
            # Still refuse the write — content composed without seeing the page would
            # discard whatever is on it. But hand back the page in this same response
            # (via _read_file, so truncation and the read-marking are identical to a
            # real read_file call) rather than burning a round-trip on the fetch.
            _current = _read_file(path)
            if not isinstance(_current, str):
                return (
                    f"Error: update_file refused — you have not read {path} yet this session. "
                    f"Call read_file on it first, then resend the complete updated content."
                )
            return (
                f"Error: update_file refused — you had not read {path} this session, so the "
                f"content you sent would have discarded what is already on the page.\n\n"
                f"Its current content is below, and is now marked as read. Merge your changes "
                f"into it and call update_file again — do NOT call read_file first.\n\n"
                f'<file path="{path}">\n{_current}\n</file>'
            )
        # Having read it once is also not enough if this session has written to it since.
        # The coverage test below compares lengths, so a stale whole-page rewrite passes
        # whenever the intervening edit left the page the same size or smaller — and then
        # silently reverts that edit while reporting success. Observed: read iran.md,
        # update_section on Overview, then update_file from the original read, and the
        # section edit was gone.
        _stale = _wiki_rel_check in _ctx()._session_stale_pages
        if _stale:
            _current = _read_file(path)      # also re-marks it read, so the retry is free
            if isinstance(_current, str):
                return (
                    f"Error: update_file refused — {path} has changed since you read it: "
                    f"your own update_section or append_section wrote to it. The content "
                    f"you sent was composed from the older version, so writing it would "
                    f"undo that edit.\n\nThe current page is below and is now marked as "
                    f"read. Merge your changes into THIS version and call update_file "
                    f"again — do NOT call read_file first.\n\n"
                    f'<file path="{path}">\n{_current}\n</file>'
                )

        # Read-at-least-once is not enough for a page longer than one read_file call can
        # return: update_file replaces the WHOLE file, so writing back content composed
        # from only the first chunk of a long page would silently discard everything
        # after it. Require that this session has actually seen every character.
        _full_len = len(_strip_system_fm_fields(p.read_text(encoding="utf-8", errors="replace")))
        _covered = _ctx()._session_read_coverage.get(_wiki_rel_check, 0)
        if _covered < _full_len:
            _next_chunk = _read_file(path, offset=_covered)
            if not isinstance(_next_chunk, str):
                return (
                    f"Error: update_file refused — you have only read the first {_covered} of "
                    f"{_full_len} chars of {path}. Call read_file with offset={_covered} to see "
                    f"the rest before writing, or your update would discard it."
                )
            # The chunk just served may itself be truncated (a page can span more than
            # two read_file-sized chunks) — check actual new coverage rather than assume
            # "the rest" was all of it, so the wording is never wrong for a long page.
            _new_covered = _ctx()._session_read_coverage.get(_wiki_rel_check, _covered)
            if _new_covered >= _full_len:
                _next_msg = "This is the rest of the page, and is now marked as read."
            else:
                _next_msg = (
                    f"This still is NOT the whole page — chars {_covered}–{_new_covered} of "
                    f"{_full_len}, marked as read. Call read_file with offset={_new_covered} "
                    f"for the remainder before writing."
                )
            return (
                f"Error: update_file refused — you have only read the first {_covered} of "
                f"{_full_len} chars of {path}. Writing now would silently discard everything "
                f"after that point.\n\n"
                f"Do not read the whole page for this. Work one section at a time: "
                f"read_section(path, section), then update_section(path, section, content) "
                f"with this source merged into that section's existing prose.\n\n{_next_msg} "
                f"If you really must revise the page as a whole, once you have seen all of it "
                f"merge your changes into the FULL content and call update_file again.\n\n"
                f'<file path="{path}" offset="{_covered}">\n{_next_chunk}\n</file>'
            )
    except ValueError:
        pass

    # Content sent without frontmatter: keep the frontmatter that is on disk rather than
    # refusing. This used to send the model away to "read the page first" — which it had
    # already done in the round before, so the instruction was unfollowable and the round
    # was spent learning nothing.
    #
    # Reattaching is safe because frontmatter is not the model's to supply anyway: created
    # and raw_source are restored from disk below, sources is merged from disk, and updated
    # is set here. The only fields it could have meant to change are title and tags, and a
    # body-only payload is not an attempt to change those. Every guard that matters still
    # runs on the reassembled file — read-before-write and full-coverage above, the shrink
    # and duplicate-heading checks below — so a genuinely truncated body is still caught.
    if not content.lstrip().startswith("---"):
        existing = p.read_text(encoding="utf-8", errors="replace")
        _fm_m = _re.match(r"^(---\s*\n.*?\n---\s*\n)", existing, _re.DOTALL)
        if _fm_m:
            log.info("update_file: %s sent without frontmatter — keeping the frontmatter on disk",
                     path)
            # Drop updated: while reattaching. It is the one frontmatter field meant to be
            # refreshed on every write, and carrying the disk value over would freeze the
            # page's date at whenever it was last edited with full content. Removing it
            # lets the "supply updated: if absent" step below set today's date.
            _fm = _re.sub(r"^updated:.*\n", "", _fm_m.group(1), flags=_re.MULTILINE)
            content = _fm + content.lstrip("\n")

    # update_file replaces the WHOLE file, so the body must be re-emitted in full on every
    # write. On a page that keeps growing, that eventually collides with the model's
    # max_tokens output budget, and the failure is not always loud: rather than being cut
    # off mid-JSON (which surfaces as a parse error), the model may quietly condense the
    # page to fit and hand back a valid but much shorter file. Nothing else here would
    # notice — the existing never-shrink rule covers only sources: frontmatter, not the
    # body. An ingest is supposed to ADD information, so a large drop means loss.
    _disk_body = _re.sub(r"^---\s*\n.*?\n---\s*\n", "",
                         p.read_text(encoding="utf-8", errors="replace"), flags=_re.DOTALL)
    _new_body = _re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, flags=_re.DOTALL)

    # A whole-page rewrite is one long completion, and on a big page the model can lose
    # track partway through and reproduce a heading (and everything under it) a second
    # time instead of merging into the first — e.g. pasting an old "## Background" back in
    # after already writing a new one. Nothing else here checks structure, only length, so
    # a duplicate can slip through even when the byte count looks like normal growth.
    # Repetition is never correct for a wiki page, so this refuses regardless of
    # allow_shrink.
    _dupes = _heading_dupes(_new_body)
    if _dupes:
        return (
            f"Error: update_file refused — the new content repeats "
            f"{'these headings' if len(_dupes) > 1 else 'this heading'} more than once: "
            f"{', '.join(repr(d) for d in _dupes)}. That usually means an old version of a "
            f"section got left in alongside a new one while rewriting the whole page.\n\n"
            f"Merge everything under each duplicated heading into a single instance of it, "
            f"then resend the complete content. If the page is large, work one section at a "
            f"time instead: read_section(path, section) then update_section(path, section, "
            f"content)."
        )

    # Same delta rule as the duplicate check: only headings this rewrite introduces. A
    # page already carrying a dated section must stay editable, or the edit that would
    # fold it away is refused too.
    _title = _fm_title(content) or _fm_title(p.read_text(encoding="utf-8", errors="replace"))
    # Rewrite `content`, not just the derived body: update_file writes `content`, so
    # patching only the copy used for checking would have validated one thing and written
    # another. Frontmatter carries no heading lines, so running the rewrite over the whole
    # file is safe.
    content, _renamed, _collided = _absorb_date_qualifiers(content, _disk_body, _title)
    _new_body = _re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, flags=_re.DOTALL)
    for _before, _after in _renamed:
        log.info("update_file: %s — dropped the date qualifier from '%s', now '%s'",
                 path, _before, _after)
    _bad = [b for b in _bad_headings(_new_body, _title)
            if _norm_heading(b[0]) not in {_norm_heading(x[0])
                                           for x in _bad_headings(_disk_body, _title)}]
    if _bad:
        return _bad_heading_error("update_file", _bad, _title, _collided)

    _disk_cmp, _new_cmp_body = _unlinked_len(_disk_body), _unlinked_len(_new_body)
    if _disk_cmp >= 2000 and _new_cmp_body < _disk_cmp * 0.6 and not allow_shrink:
        _pct = 100 - int(_new_cmp_body / _disk_cmp * 100)
        log.warning("update_file: refused %s — body would shrink %d%% (%d -> %d chars of prose)",
                    path, _pct, _disk_cmp, _new_cmp_body)
        return (
            f"Error: update_file refused — this would cut the page body by {_pct}% "
            f"({_disk_cmp} chars of prose on disk, {_new_cmp_body} in what you sent; links "
            f"are discounted). An ingest "
            f"adds a source's information to a page; it does not shorten it.\n\n"
            f"If you are folding in a new source, this is the wrong shape: work one "
            f"section at a time with read_section(path, section) then "
            f"update_section(path, section, content), merging into the existing prose. "
            f"That keeps the page a synthesis and stays within limits at any size.\n\n"
            f"If this IS a deliberate rewrite — a Regenerate (Section 6), or consolidating "
            f"redundancy the user asked you to clean up — then a large reduction is the "
            f"point, and you can say so: resend the same update_file call with "
            f"allow_shrink: true. Only do that when shrinking is the actual goal, never to "
            f"get past this message after your response ran long."
        )

    _subdir = p.parent.name
    if _subdir in ("entities", "concepts", "synthesis"):
        content = _merge_sources_field(content, p)
    is_new = False  # update_file is update-only; create_file handles new pages
    assert not is_new, "update_file invariant violated: is_new should never be True here"
    wiki_rel = str(p.relative_to(WIKI_DIR))
    if wiki_rel not in _ctx()._session_entity_pages and wiki_rel not in _ctx()._session_updated_pages:
        _ctx()._session_updated_pages.append(wiki_rel)
    # Restore system-owned scalar fields from disk — never trust LLM-supplied values.
    # Every write goes through _set_fm_field, which replaces-or-inserts against the
    # frontmatter block itself, so a field the LLM omitted can always be put back
    # regardless of which other fields are present.
    if not is_new:
        import datetime as _dt
        _disk_existing = p.read_text(encoding="utf-8", errors="replace")
        # type: is restored from disk, not taken from the caller. It is validated in
        # create_file and was checked nowhere afterwards, so a rewrite could put anything
        # in it — which is how pages ended up typed "concept}EX_HEAT_CP" and "source,url:".
        # A corrupt type is not cosmetic: _inject_sources_section renders the Sources
        # section by it, and the index groups by it. A page's type also does not change,
        # so there is nothing legitimate to take from the caller here.
        _disk_type = _re.search(r"^type:[ \t]*(\S+)", _disk_existing, _re.MULTILINE)
        if _disk_type:
            _clean = _re.match(r"[A-Za-z][A-Za-z0-9_-]*", _disk_type.group(1))
            _val = _clean.group(0).lower() if _clean else ""
            if _val in _VALID_PAGE_TYPES:
                content = _set_fm_field(content, "type", f"type: {_val}")

        # tags: is supplied by the LLM on every write and used to be passed through
        # verbatim — which is how `law-enforcement`, a tag the model wrote as markdown
        # code, reached disk and then became part of the wiki's canonical tag vocabulary
        # via _collect_tags and orientation_message(). One mechanically-correct answer
        # (drop the wrapping punctuation), so it is absorbed rather than refused.
        _tags_m = _re.search(r"^tags:.*$", content, _re.MULTILINE)
        if _tags_m:
            _canon = render_tags_line(parse_tags_line(_tags_m.group(0)))
            if _canon != _tags_m.group(0):
                log.info("update_file: %s had a malformed tags line %r — normalized to %r",
                         path, _tags_m.group(0), _canon)
                content = _set_fm_field(content, "tags", _canon)

        for _field in ("created", "raw_source"):
            _disk_m = _re.search(r"^" + _field + r":[ \t]*\S.*", _disk_existing, _re.MULTILINE)
            if _disk_m:
                content = _set_fm_field(content, _field, _disk_m.group(0))
            elif _field == "created" and not _re.search(r"^created:", content, _re.MULTILINE):
                # Missing on disk too — nothing to restore, and the LLM is told never to
                # supply it, so without this the field stays permanently absent on every
                # future write. Backfill from the file's own mtime: not the true original
                # creation date (unknowable now), but the best evidence available, and
                # closer to reality than "today" for a page that may be old.
                _backfill = _dt.date.fromtimestamp(p.stat().st_mtime).isoformat()
                log.warning("update_file: %s had no created: on disk — backfilling %s from mtime",
                            path, _backfill)
                content = _set_fm_field(content, "created", f"created: {_backfill}")
        # updated: is meant to be freshly supplied by the LLM on every write, so it is not
        # restored from disk — but omitting it must not silently drop the field.
        if not _re.search(r"^updated:[ \t]*\S", content, _re.MULTILINE):
            content = _set_fm_field(content, "updated", f"updated: {_dt.date.today().isoformat()}")
    if allow_shrink and _disk_cmp >= 2000 and _new_cmp_body < _disk_cmp * 0.6:
        log.warning("update_file: %s shrank %d%% (%d -> %d chars) with allow_shrink — "
                    "previous version is in wiki/.history if this was wrong",
                    path, 100 - int(_new_cmp_body / _disk_cmp * 100),
                    _disk_cmp, _new_cmp_body)
    content = _strip_broken_wiki_links(content, p)
    # A whole-page rewrite routinely omits the H1, the same way it omits frontmatter.
    # Restore it from the title rather than refusing: it is derivable, so a refusal would
    # buy nothing but a round.
    _fm_m = _re.match(r"^(---\s*\n.*?\n---\s*\n)", content, _re.DOTALL)
    if _fm_m:
        _t = _fm_title(content)
        if _t:
            content = _fm_m.group(1) + ensure_h1(content[_fm_m.end():], _t)
    content = normalize_timeline(content)
    content = sort_lookup_lists(content)
    content = _inject_sources_section(content, p)
    _atomic_write(p, content)
    _autolink_now(p)
    return f"Written {len(content)} bytes to {path}"


def _norm_heading(s: str) -> str:
    """Comparison key for headings. Two headings that differ only by trailing punctuation,
    case, emphasis or spacing name the same section — treating them as different is how a
    page ends up with 'Key Policies' and 'Key Policies:' side by side."""
    s = re.sub(r"[*_`]", "", s).strip().lower()
    s = s.replace("&", " and ")     # "Key Works & Products" and "Key Works and Products"
    s = re.sub(r"\s+", " ", s)
    return s.rstrip(" :.-–—")


def _heading_dupes(body: str) -> "list[str]":
    """Headings appearing more than once in `body`, in the form they were first written.

    Duplicate headings are never correct on a wiki page, and they arrive by several
    routes — a whole-page rewrite that pastes an old section back beside its replacement,
    a section update whose content repeats the heading, a create that repeats one. Every
    write path checks through here so they cannot differ about what counts as a duplicate.
    Compared at the same level and on the normalized key, so '## Foo' and '## Foo:' collide
    while '## Foo' and '### Foo' — a heading and a genuine subheading — do not.
    """
    seen: dict = {}
    dupe_keys: set = set()
    dupes = []
    for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
        key = (len(m.group(1)), _norm_heading(m.group(2)))
        if key in seen and key not in dupe_keys:
            dupe_keys.add(key)
            dupes.append(seen[key])
        seen.setdefault(key, m.group(2).strip())
    return dupes


# A heading naming a date. Deliberately stricter than the one section_inventory.py reports
# with, because this one refuses writes: a bare month name matches there and would fire on
# "What It May Mean" here, so a month only counts when a number follows it ("May 2026",
# "March 3"). A four-digit 19xx/20xx year counts anywhere.
_DATED_HEADING_RE = re.compile(
    r"\b(?:19|20)\d{2}\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r"(?:uary|ruary|ch|il|e|y|ust|tember|ober|ember)?\b[ ,]+\d",
    re.IGNORECASE)

# **A heading that OPENS with a year is a named event, and refusing it was wrong.** Asked
# directly: *"Why wouldn't 2026 Midterm Elections be a valid topic, and I know 'Midterm
# Elections' aren't better. What problem are we trying to solve with the date stuff and is
# there a better way to go about that?"* Both halves of that are right.
#
# The rule it removes was a PROXY for section proliferation — one article producing a
# heading per headline — and measured against the eleven sections that prompted it, the
# proxy catches three: one dated, two with "Recent". **Eight of eleven had neither**
# (Leadership, Legal Challenges, Political Treatment x2, Election Reporting, Political
# Advertising Role, State Legislative Initiatives, Contemporary Political Proposals), so
# the rule missed the majority of the thing it existed for while refusing names that are
# correct. `_session_new_sections` is the guard that actually addresses it.
#
# **And the refusal pushed toward a WORSE name, which is the user's point.** Told to drop
# the year, the model writes "## Senate Campaign" — which cannot hold two campaigns, so the
# next ingest either overwrites it or adds a second undated section beside it. The refusal
# made the pile more likely, not less.
#
# **The rule's own justification argues the other way.** It said a section "is revised in
# place forever", which is true of "## Recent Developments" — nothing revises it and it
# claims to be current for ever — and false of "## 2026 Midterm Elections", which is about
# a bounded event and is correct for ever BECAUSE it carries the year. `_TRAILING_DATE_RE`'s
# comment below had already conceded the distinction ("in '2026 Outbreak' the date is the
# subject, and stripping it would leave 'Outbreak', which names nothing") and then refused
# it anyway.
#
# The seam is POSITION, which the absorber already used: a trailing "(2026)" is a qualifier
# bolted onto a standing topic and is dropped; a leading year is part of a proper name and
# is kept. A year with nothing after it is not a name — "## 2026" names no subject — so at
# least one more word is required.
_NAMED_EVENT_HEADING_RE = re.compile(r"^(?:19|20)\d{2}(?:\s*[-–—]\s*(?:19|20)\d{2})?\s+\S")

# A heading naming RECENCY rather than a subject: "Recent Developments", "Latest News",
# "Current Updates". This is the dated-heading mistake with the date left implicit, and it
# is worse: "## 2026 Senate Campaign" at least says which year it froze at, while "Recent
# Developments" claims to be current forever and nothing ever revises it. An observed
# ingest created eleven new sections on one article, three of them this shape.
#
# **A recency qualifier is required — a bare noun is never refused.** "## Controversies" is
# a legitimate standing section on a person's page, "## Events" on a festival's, and
# refusing those would be the crying-wolf failure every report in this project is built to
# avoid. It is the qualifier that turns a subject into a changelog.
_RECENCY_HEADING_RE = re.compile(
    r"^(?:most\s+)?(?:recent|recently|latest|newest|new|current|ongoing|upcoming)\s+"
    r"(?:developments?|controversies|controversy|news|updates?|events?|happenings|"
    r"headlines|activity|activities|items?|additions?)\s*$",
    re.IGNORECASE)

#: New sections one session may create on one EXISTING page before it is refused. Two is
#: an article that genuinely opened a subject the page lacked; three from one article is
#: the pile.
_NEW_SECTIONS_PER_PAGE = 2


def _new_section_budget(path: str, section: str, existing: "list") -> "tuple":
    """Refuse the Nth new section this session has added to one page. Returns (refusal, note).

    **This is what the dated-heading refusal was reaching for and could not see.** Measured
    on the ingest that prompted it: one article created ELEVEN new sections on existing
    pages, and of those, one carried a date and two carried "Recent" — so the name-shaped
    rules caught three and **eight walked through** (Leadership, Legal Challenges, Political
    Treatment x2, Election Reporting, Political Advertising Role, State Legislative
    Initiatives, Contemporary Political Proposals). None of those eight is a bad NAME. The
    defect is the count, so the count is what this measures.

    Scoped per PAGE per session, not per wiki and not for ever: a page legitimately grows
    sections over its life, and two different articles each adding one is exactly how it
    should. What is wrong is one article turning one page into a changelog of headings.

    **It REFUSES rather than reporting, which `append_section`'s own duplicate-name note
    deliberately does not** — and the difference is that this refusal can name a move that
    works. The duplicate-name case cannot: deciding that "Political Stances" and
    "Positions" are one subject is a judgement, and a refusal would have no escape hatch.
    Here the alternatives are concrete and already exist — an existing section, a timeline
    entry, or a page of the event's own — so the model has somewhere to go. The budget is
    per page, so the escape hatch of last resort is a different page, which is usually the
    right answer anyway.
    """
    try:
        seen = _ctx()._session_new_sections
    except Exception:
        return None, ""
    n = seen.get(path, 0)
    if n < _NEW_SECTIONS_PER_PAGE:
        # The second one says so. A warning that arrives WITH the write is cheap; the model
        # is about to decide where the next paragraph goes and this is what it needs then.
        if n == _NEW_SECTIONS_PER_PAGE - 1:
            return None, (
                f"\n\nNOTE: that is the {n + 1}nd new section this session has created on "
                f"{path}. One more will be refused. A page that gains a heading per "
                f"article becomes a changelog of headings — if more of this article "
                f"belongs here, put it in a section that already exists, or give the "
                f"event its own page.")
        return None, ""
    return (
        f"Error: append_section refused — this session has already created "
        f"{n} new sections on {path}, and this would be another. One article should not "
        f"restructure a page.\n\n"
        f"That is the pile this guard exists to stop: an observed ingest created eleven "
        f"new sections on existing pages from a single article, and a page with a heading "
        f"per article is a changelog wearing section headings.\n\n"
        f"Do one of these instead:\n"
        f"  1. Put it in a section that is already there → update_section(path, "
        f"section=…, content=…). The page has: {', '.join(existing) or '(none)'}.\n"
        f"  2. One entry in an unfolding sequence → add_timeline_entry(path, date, text).\n"
        f"  3. The event is the SUBJECT rather than this page being a participant in it → "
        f"give it its own page with create_file. That is the only thing the autolinker can "
        f"link, so it is findable from every page that mentions it, for ever.\n\n"
        f"The text is not wasted — every option above keeps it."), ""


_OPENER = {"entity": "Overview", "concept": "Definition"}


def _bad_headings(body: str, title: str) -> "list[tuple]":
    """Headings that are structurally wrong for the page, as (heading, reason) pairs.

    Two rules, both mechanical — no judgment about whether a heading is the *best* name,
    only whether it can be a section at all:

      named after the page   "## Cybersecurity" on cybersecurity.md. A page's body is not
                             a section of itself; the material belongs under Overview or
                             whichever section actually covers it. Level 1 is exempt —
                             that is the page's own H1.
      contains a link        "## [Atheism](../sources/atheism-wikipedia-2026.md)". Every
                             section tool addresses a heading by its text, so link syntax
                             inside one makes the section hard to reach — read_section
                             and update_section are asked for "Atheism" and do not find
                             it. The autolinker cannot cause this (it skips heading lines
                             outright), so a heading link is always hand-written.
      names a date           "## Current Standing (May 2026)" — a date used as a
                             QUALIFIER on a standing topic. A heading that OPENS with a
                             year is exempt, because there the date is the subject's
                             name: "## 2026 Midterm Elections" is about a bounded event
                             and stays correct for ever, where "## Midterm Elections"
                             cannot hold two of them. See _NAMED_EVENT_HEADING_RE for why
                             that exemption replaced a blanket refusal, and
                             _session_new_sections for the guard that addresses what the
                             blanket one was aimed at.
      names recency          "## Recent Developments". The dated-heading mistake with the
                             date left implicit, and worse: a dated heading at least says
                             which year it froze at. A recency QUALIFIER is required — a
                             bare "## Controversies" or "## Events" is a legitimate
                             standing section and is never refused.

    Shared by every write path so they cannot disagree about what counts, and reported as
    a delta by the update paths — a page that already carries one has to stay editable,
    the same lesson the duplicate-heading check learned.
    """
    bad = []
    want_title = _norm_heading(title) if title else None
    for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
        level, name = len(m.group(1)), m.group(2).strip()
        if level > 1 and want_title and _norm_heading(name) == want_title:
            bad.append((name, "repeats the page's own title"))
        elif _MD_LINK_RE.search(name):
            bad.append((name, "contains a link"))
        elif (_DATED_HEADING_RE.search(name)
                and not _NAMED_EVENT_HEADING_RE.match(name)):
            bad.append((name, "names a date"))
        elif _RECENCY_HEADING_RE.match(name):
            bad.append((name, "names recency"))
    return bad


# A date sitting at the END of a heading as a qualifier: "(2026)", "(2025–2026)",
# "(As of June 2026)", "in 2026", ", 2026". Strip it and a standing heading remains, with
# its body untouched and still correct — the prose says when. A date at the FRONT is not
# this: in "2026 Outbreak" or "1976 Chowchilla Kidnapping" the date is the subject, and
# stripping it would leave "Outbreak", which names nothing. Those stay refused, and the
# refusal points at add_timeline_entry, which is where that material actually belongs.
_TRAILING_DATE_RE = re.compile(
    r"(?:\s*\((?:as of\s+)?[^)]*\b(?:19|20)\d{2}\b[^)]*\)"
    r"|\s*(?:,|\bin\b|\bas of\b|\bduring\b|\bthrough\b)\s+"
    r"(?:[A-Za-z]+\s+)?(?:19|20)\d{2}\s*(?:[-–—]\s*(?:19|20)\d{2})?)\s*$",
    re.IGNORECASE)


def _absorb_date_qualifiers(new_body: str, old_body: str = "", title: str = "") -> "tuple":
    """Rewrite "Fiscal Challenges (2026)" to "Fiscal Challenges" where that is safe.

    Refusing these cost a full round (observed: round 30, 62 messages) and, unlike the
    opener swap, the model cannot fix one by renaming — it is told the section is invalid
    and has to decide where the text goes instead. But most of them do not need that
    decision: on a sample of 25 real dated headings from the live wiki, 17 were a standing
    heading with a date bolted on the end, and dropping the date leaves exactly the
    heading the section should have had.

    Only headings this edit INTRODUCES are touched, so an unrelated edit never quietly
    renames sections out from under the session. A rewrite is also skipped when the
    stripped name would collide with a heading already on the page — that is a merge, and
    merging is a judgment call, so it stays a refusal that names the section to merge into.

    `title` is the page's own title, and a rewrite is skipped when stripping would produce
    it: "Cybersecurity in 2026" on cybersecurity.md would become "Cybersecurity", which
    breaks the separate rule that a page is not a section of itself. Renaming one violation
    into another is worse than not renaming, because the refusal would then quote a heading
    the model never wrote and could not act on.

    Returns (body, [(before, after)], [(heading, why-not) that could not be renamed]),
    where why-not is the existing section to merge into, or the page title.
    """
    old_keys = {_norm_heading(m.group(1)) for m in
                re.finditer(r"^#{1,6}[ \t]*(\S.*?)[ \t]*$", old_body, re.MULTILINE)}
    present = {_norm_heading(m.group(1)) for m in
               re.finditer(r"^#{1,6}[ \t]*(\S.*?)[ \t]*$", new_body, re.MULTILINE)} | old_keys

    renames, collisions = [], []

    def _fix(m):
        prefix, name = m.group(1), m.group(2).strip()
        if _norm_heading(name) in old_keys or not _DATED_HEADING_RE.search(name):
            return m.group(0)                      # pre-existing, or not dated at all
        stripped = _TRAILING_DATE_RE.sub("", name).strip(" -–—:,")
        # Must leave a real name behind: something with letters in it, and not just the
        # word the date was qualifying.
        if stripped == name or not re.search(r"[A-Za-z]{2}", stripped):
            return m.group(0)
        if _DATED_HEADING_RE.search(stripped):     # more than one date in there
            return m.group(0)
        if title and _norm_heading(stripped) == _norm_heading(title):
            collisions.append((name, ("title", title)))
            return m.group(0)
        if _norm_heading(stripped) in present:
            collisions.append((name, ("section", stripped)))
            return m.group(0)
        present.add(_norm_heading(stripped))
        renames.append((name, stripped))
        return prefix + stripped

    body = re.sub(r"^(#{1,6}[ \t]*)(\S.*?)[ \t]*$", _fix, new_body, flags=re.MULTILINE)
    return body, renames, collisions


def _bad_heading_error(tool: str, bad: "list[tuple]", title: str,
                       collided: "list[tuple] | None" = None, bare: bool = False) -> str:
    """The refusal text for _bad_headings, phrased so the next move is obvious."""
    lines = []
    _merge_into = {name: existing for name, existing in (collided or [])}
    for name, reason in bad:
        if reason == "contains a link":
            plain = _MD_LINK_RE.sub(r"\1", name).strip()
            lines.append(
                f"  '{name}' — contains a markdown link. Headings are plain text: every "
                f"section tool finds a section by its heading text, so a link in one "
                f"makes the section unreachable by name. Write the heading as "
                f"'{plain}'. Links belong in the prose "
                f"underneath, and you do not write them by hand there either — the "
                f"autolinker adds them.")
        elif reason == "names a date" and _merge_into.get(name, ("",))[0] == "section":
            _existing = _merge_into[name][1]
            lines.append(
                f"  '{name}' — names a date, and the page already has a '{_existing}' "
                f"section. Dropping the date would have given the page two of those, so "
                f"this one is not a rename: merge the text into the existing "
                f"'{_existing}' and drop this heading.")
        elif reason == "names a date" and _merge_into.get(name, ("",))[0] == "title":
            lines.append(
                f"  '{name}' — names a date, and dropping the date would leave "
                f"'{_merge_into[name][1]}', which is the page's own title. The page is "
                f"already about that subject, so it cannot also be one section of itself. "
                f"Put this material under Overview, or under a heading describing what it "
                f"actually covers.")
        elif reason == "names a date":
            lines.append(
                f"  '{name}' — names a date. Sections are permanent and get revised in "
                f"place; a dated one is a changelog entry that nothing will ever update. "
                f"A date at the FRONT of a heading names the event itself rather than "
                f"qualifying a standing section, so there is nothing to strip. If the "
                f"page is about an unfolding event, this is a Timeline entry — call "
                f"add_timeline_entry. Otherwise fold the material into the standing "
                f"section it belongs to (Overview, Background, Positions, …) "
                f"and say when it happened in the prose.")
        elif reason == "names recency":
            lines.append(
                f"  '{name}' — names recency, not a subject. It is a changelog: nothing "
                f"will ever revise it, the next ingest adds its own news underneath, and "
                f"in a year the heading still claims to be current. Name the SUBJECT of "
                f"the material instead — what it is about, with no "
                f"'Recent'/'Latest'/'Current' in front of it. A year is allowed when it "
                f"is part of the event's name ('2026 Midterm Elections'); it is the "
                f"recency word that makes a changelog. If the material is one "
                f"entry in an unfolding sequence it is a Timeline entry "
                f"(add_timeline_entry); if it is a story in its own right, give it its "
                f"own page with create_file.")
        else:
            lines.append(
                f"  '{name}' — repeats the page title {title!r}. The whole page is about "
                f"that subject, so it cannot also be one section of itself. Drop this "
                f"heading and put its text under Overview, or give the section a name "
                f"describing what it actually covers.")
    body = (f"{'These headings are' if len(bad) > 1 else 'This heading is'} not a valid "
            f"section:\n" + "\n".join(lines))
    if bare:
        return body          # for a caller collecting several problems into one refusal
    return f"Error: {tool} refused — {body[0].lower()}{body[1:]}\n\nFix and resend."


# Exactly one '#', then required whitespace. Without the (?!#) and the + this matches
# "## Overview" too — group 1 becomes "# Overview" — and a body opening with its first
# section gets that section's heading REPLACED by the title instead of gaining an H1
# above it. Caught by reading the output of the first test, not by the regex looking wrong.
_H1_RE = re.compile(r"\A\s*#(?!#)[ \t]+(\S[^\n]*?)[ \t]*\n")


def ensure_h1(body: str, title: str) -> str:
    """Make the body open with `# {title}`, the page's own heading.

    The wiki is plain markdown and meant to be readable in anything — glow, mdcat, GitHub,
    a text editor — none of which know about `title:` frontmatter. Without an H1 those
    readers see a page with no name on it. The web UI renders the title in its top bar
    instead and strips this line, so it is not shown twice there.

    The frontmatter title is authoritative, so a leading H1 that says something else is
    rewritten rather than left to drift — rename_page.py already moves `title:` and the H1
    together on the same assumption. Only the FIRST heading is touched, and only when it
    is level 1: a `## Overview` at the top means the page has no H1 and one is inserted
    above it, and nothing deeper down is ever considered.
    """
    if not title:
        return body
    m = _H1_RE.match(body)
    if m:
        if m.group(1).strip() == title:
            return body
        return f"# {title}\n" + body[m.end():]
    return f"# {title}\n\n" + body.lstrip("\n")


def demote_stray_h1s(body: str, title: str) -> "tuple[str, list[str]]":
    """Rewrite a SECTION written as `# Name` into `## Name`. Returns (body, demoted names).

    The page's own H1 is the first line and `ensure_h1` owns it. Anything else at level 1 is
    a section written one `#` short, and the damage is subtler than it looks. Measured
    rather than assumed: `read_section` DOES find such a section and `update_section` DOES
    rewrite it, so it is not unreachable. What it is, is **invisible to every listing**,
    because `_page_section_names` skips level-1 headings — so it is missing from the
    `read_file` outline, from the "other sections on this page" hints, and from
    `section_inventory.py`, and `_bad_headings` exempts it so nothing ever reports it
    either. The page has content that the page's own map denies.

    (CLAUDE.md said such a section "can never be read or edited by the section tools". That
    is not true, and the real failure is worse for being quieter: a listing that omits a
    section is a listing an agent plans from.)

    Observed on artificial-intelligence.md, which carried `# Applications` and `# Current
    Debates & Challenges`. Asked to reorganize it, the model read an outline naming neither
    — it planned a restructure of a page whose two largest sections it could not see.

    One mechanically-correct answer (add a `#`), so heal_pages absorbs it rather than
    reporting it — principle 1. Two things it must not do:

      * touch the page's own opening H1, which is why the first heading is skipped; and
      * touch a `#` inside a fenced code block, where it is a shell comment or a C
        preprocessor line and not a heading at all. A pass that "fixed" those would
        corrupt every page quoting a script.

    An H1 whose text IS the page title is left alone and reported, not demoted: demoting it
    would manufacture a `## <page title>` section, which the heading rules refuse, so the
    fix would be one violation traded for another (principle 4).
    """
    lines = body.splitlines(keepends=True)
    out, demoted, in_fence, seen_heading = [], [], False, False
    norm_title = _norm_heading(title) if title else ""
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out.append(line)
            continue
        m = re.match(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", line.rstrip("\n")) if not in_fence else None
        if not m:
            out.append(line)
            continue
        if not seen_heading:
            # The page's own H1 (or, on a page with none, whatever heading comes first).
            seen_heading = True
            out.append(line)
            continue
        if len(m.group(1)) == 1 and _norm_heading(m.group(2)) != norm_title:
            demoted.append(m.group(2))
            nl = "\n" if line.endswith("\n") else ""
            out.append(f"## {m.group(2)}{nl}")
        else:
            out.append(line)
    return "".join(out), demoted


def page_display_title(text: str, stem: str) -> str:
    """The name to show for a page: its frontmatter title, or the slug if it has none.

    The slug is a fallback, not a source. Deriving the title from the filename —
    stem.replace("-", " ").title() — round-trips only for names that happen to be plain
    words: "jd-vance" renders "Jd Vance", "ai-safety" renders "Ai Safety", "u-s-senate"
    renders "U S Senate", and "pg-e" renders "Pg E" for a page titled "Pacific Gas &
    Electric". The frontmatter title is the one the rest of the system already treats as
    authoritative — it is what lookup_titles matches and what the autolinker links.
    """
    return _fm_title(text) or (stem.replace("-", " ").title() if stem else "")


def _fm_title(text: str) -> str:
    """The title: from a page's frontmatter, or "" if it has none.

    THE one way a title is read. There were nine copies of this regex in two different
    variants — `["\\']?(.+?)["\\']?` in seven places, `"?([^"\\n]+)"?` in two — and none of
    them stripped a backtick, so a title the model wrote as code entered the autolinker's
    title map WITH the backticks and could then only match text spelled the same way: a
    permanent silent miss, the Noah's-Ark symptom class again. Every caller goes through
    here so they cannot disagree about a page's own name.
    """
    m = re.search(r"^title:[ \t]*(.*?)[ \t]*$", text, re.MULTILINE)
    return fm_scalar(m.group(1)) if m else ""


def _sections_fully_shown(chunk: str, reached_eof: bool) -> "list[str]":
    """Heading names (lowercased) whose entire section body appears inside `chunk`.

    Used to credit a read_file call that returned only part of a page: a section counts as
    read when the chunk contains its heading *and* the heading that ends it — the next one
    at the same or a higher level. The final section in the chunk is only complete if the
    chunk ran to the end of the file; otherwise its text may continue past the cut.

    Works on the visible text alone rather than on character offsets, so it stays correct
    however the chunk was sliced.
    """
    heads = [(len(m.group(1)), m.group(2).strip().lower())
             for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", chunk, re.MULTILINE)]
    done = []
    for i, (level, name) in enumerate(heads):
        closed = any(lv <= level for lv, _ in heads[i + 1:])
        if closed or reached_eof:
            done.append(name)
    return done


def _find_section(body: str, section: str):
    """Locate a section by heading. Returns (heading_line, content_start, content_end)
    where content spans from just after the heading to just before the next heading at
    the same or a higher level, or None if the heading isn't present."""
    hm = re.search(r"^(#{1,6})[ \t]*" + re.escape(section) + r"[ \t]*$",
                   body, re.MULTILINE | re.IGNORECASE)
    if not hm:
        # Retry on the normalized key before reporting the section absent. Asking for
        # "Key Policies:" or "**Key Policies**" or a doubled space is asking for the
        # section that is plainly there, and answering "no such section" sends the model
        # to append_section to create a second one — or, once that also matched
        # normalized, simply wastes the round. Same key append_section uses, so the two
        # cannot disagree about which heading a name refers to.
        want = _norm_heading(section)
        for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
            if _norm_heading(m.group(2)) == want:
                hm = m
                break
    if not hm:
        return None
    level = len(hm.group(1))
    nxt = re.compile(r"^#{1," + str(level) + r"}[ \t]*\S", re.MULTILINE)
    nm = nxt.search(body, hm.end())
    return hm.group(0), hm.end(), (nm.start() if nm else len(body))


def immutable_page_reason(p: "Path") -> "str | None":
    """Why this page may not be rewritten, or None if it may. **Structural, not stylistic.**

    Hoisted out of `_section_guard` because **the web editor did not consult it and the
    agent tools did**, so a rule described here as an invariant held on one door and not
    the other. Asked for as *"Close the holes. If I need to I have vim."* — which is the
    right call and the reason the gap was tolerable until now: a shell on the box is a
    deliberate, visible way round, where an unguarded HTTP route is an accident waiting for
    whoever next writes a client.

    The two rules are not ingest-accretion guards — those police a summary growing a
    sentence per article, and a person deliberately reorganizing a page is not doing that.
    These are about what the wiki IS:

    - **A source page is a snapshot of a raw source.** Editing one rewrites the evidence a
      synthesis was drawn from, so the page stops being a record of what the article said.
    - **`log.md` and `index.md` are generated**, and `_snapshot_version` skips both — so an
      edit to either is **not revertable**, which disqualifies it on its own. Every other
      write in this system can be undone from `/wiki/<path>/history`; these cannot.

    Containment and existence stay with the caller: the agent tools take a repo-relative
    string and the routes take a wiki-relative one, and each has its own answer for a path
    that is not there.
    """
    rp = p.resolve()
    for _reserved in _GENERATED_PAGES:
        if rp == (WIKI_DIR / _reserved).resolve():
            return (f"wiki/{_reserved} is generated and is not revertable — "
                    f"_snapshot_version skips it, so an edit here could not be undone.")
    try:
        rp.relative_to((WIKI_DIR / "sources").resolve())
        return ("wiki/sources/ pages are immutable — a source page is a snapshot of what a "
                "raw source said. Put the information on the relevant entity or concept "
                "page instead.")
    except ValueError:
        pass
    return None


def _section_guard(path: str, for_write: bool = True):
    """Shared validation for the section tools. Returns (Path, error_string_or_None).

    **`for_write` exists because this guard served a READ and refused it as a write.**
    Reported from a curation client: reading one section of a `wiki/sources/` page came
    back *"refused — wiki/sources/ pages are immutable… Put the information on the relevant
    entity or concept page instead"*, which answers a question nobody asked — nothing was
    being written. `read_file` on the same page returns it in full, so one page was both
    readable and unreadable depending on which tool asked, and the workaround was to read
    from the top with an offset: more rounds, for the same bytes.

    This is the "one rule holding at the wrong door" shape that the Edit-button fix
    recorded, arriving inverted — there a write rule was MISSING from a door, here it is
    present on a door that is not a write. Immutability governs writes; a snapshot of what
    a source said is exactly the thing a curation pass needs to READ, and
    `which_source`'s third route is reading those very `## Claims`.

    The default is `True`, so the two write callers keep the strict behaviour without being
    touched, and a section tool added later is strict until it says otherwise — the failure
    direction that costs a refusal rather than a bad write.
    """
    p = REPO_ROOT / path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        _verb = "edited" if for_write else "read"
        return p, f"Error: only pages inside wiki/ can be {_verb}. Got: {path}"
    if not p.exists():
        if not for_write:
            return p, f"Error: refused — {path} does not exist.{_elsewhere_hint(p)}"
        return p, (f"Error: refused — {path} does not exist."
                   f"{_elsewhere_hint(p) or ' Use create_file for new pages.'}")
    if for_write:
        _why = immutable_page_reason(p)
        if _why:
            return p, f"Error: refused — {_why}"
    return p, None


def _read_section(args: dict) -> str:
    """Return one section of a page, so it can be rewritten without loading the whole page."""
    path    = args.get("path", "")
    section = (args.get("section") or "").strip()
    if not path or not section:
        return ('Error: read_section requires "path" and "section".')
    # for_write=False: a source page is READ-only, not unreadable, and this tool writes
    # nothing. See _section_guard.
    p, err = _section_guard(path, for_write=False)
    if err:
        return err

    content = p.read_text(encoding="utf-8", errors="replace")
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    body = content[fm_m.end():] if fm_m else content
    found = _find_section(body, section)
    if not found:
        # The page's shape, with each section's opening, rather than a bare list of names.
        # Two costs this removes, both seen in a single live ingest: the list was built
        # from a raw findall, so a page whose H1 is "Donald Trump" offered "Donald Trump"
        # as a section; and 736 pages have no Overview, so the schema-correct first guess
        # misses, and a name-only reply sends the agent back for a second read before it
        # can write. With the openings included it can pick AND compose in one round.
        _t = _fm_title(content)
        _digest = _page_outline(body, _t, preview=_OUTLINE_PREVIEW)
        heads = [n for _, n in _page_section_names(body, _t)]
        return (f"Error: {path} has no section '{section}'.\n\n{_digest}\n\n"
                f"Pick the one this material belongs to and call update_section on it, or "
                f"append_section to add a new section. Do not re-read the page first — its "
                f"sections are above.")
    heading, start, end = found
    wiki_rel = str(p.relative_to(WIKI_DIR))
    _note_route_taken(wiki_rel, "read_section")
    _ctx()._session_read_sections.add((wiki_rel, section.strip().lower()))

    # Also hand back the page's outline. Without it the agent is choosing a section blind
    # from the standard template and only discovers the page's real structure by guessing
    # wrong — which costs a round-trip and biases everything toward "Overview". Listing
    # them here is free and lets it correct course in the same round.
    # Exclude the page's own H1 title (matched against frontmatter, not by heading level —
    # some pages carry a real section at H1) and the auto-generated Sources section.
    _page_title = _fm_title(content).lower()
    _skip = {"sources", section.strip().lower()} | ({_page_title} if _page_title else set())
    others = [h for h in re.findall(r"^#{1,6}[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE)
              if h.strip().lower() not in _skip]
    outline = (f"\n\n[Other sections on this page: {', '.join(others)}. "
               f"Put the new information wherever it actually belongs.]") if others else ""
    # Capped by _section_handback when the section is too long to re-emit. Read coverage
    # is still credited above, deliberately: both handback doors cap now, so withholding
    # the credit would only bounce the agent into update_section's refusal for the same
    # outline a round later. The gate on a condensed rewrite is the shrink guard, which
    # names append_section for exactly this size of section.
    return f"{_section_handback(path, section, heading, body[start:end].strip())}{outline}"


_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
# Compiled once: the autolinker calls these per regex match, which on a large page
# means hundreds of thousands of times per run.
_INNER_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")
_WORD_RE = re.compile(r"\w+")

# A bare URL sitting in prose. The autolinker has to consume these the same way it
# consumes existing markdown links, or a title that happens to appear in a path gets
# linked INSIDE the URL: "https://example.com/meta/page" became
# "https://example.com/[meta](../entities/meta.md)/page", which is a broken URL and a
# link to a page the sentence was not talking about. Parens stop the match, so a
# Wikipedia-style "..._(disambiguation)" tail is left out rather than risking a runaway.
# Group 1's link pattern, tolerant of ONE level of brackets in the display text. The
# plain "\[[^\]]*\]" mis-parses a malformed "[[a](b)](c)": it consumes "[[a](b)" and
# leaves "](c)" behind, so the scanner meets that path as bare text and the title inside
# it gets linked — wrapping another layer, every pass, forever. That is the engine that
# took one page to twenty-eight layers of nesting. Whatever writes the malformed link in
# the first place, group 1 must not hand its interior back to group 2.
_LINK_G1 = r"\[(?:[^\[\]]|\[[^\]]*\])*\]\([^)]*\)"
_BARE_URL = r"(?:https?|ftp)://[^\s<>()\[\]]+"
# The same hazard without a scheme: a relative wiki path written in prose. The autolinker
# linked titles inside one — "../sources/backgammon-wikipedia.md" became
# "../sources/[backgammon](../sources/backgammon-wikipedia.md)-[wikipedia](../concepts/wikipedia.md).md"
# — and once a link is in there, group 1 protects it, so the next run nests another layer
# around it. A path is not prose, exactly like a URL.
# Directories optional: "backgammon-wikipedia.md" on its own is the same hazard as
# "../sources/backgammon-wikipedia.md", and a bare filename is how prose usually
# names a page. The lookbehind keeps it from starting mid-token.
_BARE_PATH = r"(?<![\w/.\-])(?:\.{1,2}/)*(?:[\w.\-]+/)*[\w.\-]+\.md"
# An inline code span is a literal — a command, a filename, an identifier — not prose.
# Reported: `container.exe` became `[container](../concepts/container.md).exe`, inside the
# backticks. _BARE_PATH could not help, since it covers only `.md`; the general rule is
# that nothing inside code is prose, whatever the extension.
#
# Longest run of backticks first, because CommonMark closes a span only on a run of the
# SAME length — ``a ` b`` is one span containing a backtick, and matching the single first
# would end it at the wrong place. Kept on one line (no DOTALL): a span does not span a
# blank line, and the scanner is per-line anyway.
#
# <code> and <pre> too. render_md passes HTML through, so a page can carry them, and they
# were being linked inside exactly like the backtick form.
# A span opened with N backticks closes on a run of N, and may CONTAIN shorter runs:
# ``docker ` ps`` is one span holding a backtick. Written out per length rather than with a
# backreference, because this goes inside group 1 of the combined regex and a capture group
# there would renumber the title group. The first version used `[^`\n]*` for all three
# lengths, which cannot hold the inner tick — so the two-tick span never matched and the
# golden corpus recorded `` ``[docker](…) ` ps`` `` as correct, which is the baseline-
# enshrines-the-bug trap this corpus exists to catch.
_CODE_SPAN = (r"```(?:[^`\n]|`(?!``))*```"
              r"|``(?:[^`\n]|`(?!`))*``"
              r"|`[^`\n]*`"
              r"|<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>")
_CODE_SPAN_RE = re.compile(_CODE_SPAN, re.DOTALL)
# Prevention alone freezes the damage, which is the lesson _MANGLED_URL_RE already paid
# for: once a link is inside a code span, group 1 protects it, so the very mechanism that
# stops new ones from appearing is what keeps the existing ones forever. The pages already
# carry these, so they are flattened back to text on the next write or relink.
#
# Scoped to links the autolinker itself would have written — a relative path ending .md —
# so a page DOCUMENTING markdown, with `[text](url)` in a code span as an example, is left
# exactly as its author wrote it.
_CODE_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(((?:\.{1,2}/)*(?:[\w.\-]+/)*[\w.\-]+\.md)\)")


def _map_in_code(text: str, fn) -> tuple:
    """Apply `fn` to every code span and fenced block in `text`, nothing else.

    `fn(str) -> (str, int)`; returns (text, total). The walk is shared by every pass that
    has to tell code from prose, because getting it wrong twice in two ways is how the
    autolinker ended up linking inside a ```sh block a reader copies into a terminal.
    A fence closes only on a run of its OWN character at least as long, or a `~~~` inside
    a ``` block resumes treating lines as prose mid-block.
    """
    total = 0

    def _apply(s):
        nonlocal total
        s2, k = fn(s)
        total += k
        return s2

    out, fence = [], ""
    for ln in text.split("\n"):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
        if fence:
            # Inside a block: the whole line is code, including the closing fence line.
            out.append(_apply(ln))
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            continue
        if m:
            fence = m.group(1)
            out.append(_apply(ln))
            continue
        out.append(_CODE_SPAN_RE.sub(lambda mm: _apply(mm.group(0)), ln))
    return "\n".join(out), total


def _map_outside_code(text: str, fn) -> tuple:
    """The complement: apply `fn` to prose only, leaving code spans and blocks alone.

    The inverse of `_map_in_code` and deliberately built on the same walk, so the two
    cannot disagree about where a fence ends.
    """
    total = 0

    def _apply(s):
        nonlocal total
        s2, k = fn(s)
        total += k
        return s2

    out, fence = [], ""
    for ln in text.split("\n"):
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
        if fence:
            out.append(ln)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            continue
        if m:
            fence = m.group(1)
            out.append(ln)
            continue
        # Split the line on code spans and transform only the gaps between them.
        pos, pieces = 0, []
        for mm in _CODE_SPAN_RE.finditer(ln):
            pieces.append(_apply(ln[pos:mm.start()]))
            pieces.append(mm.group(0))
            pos = mm.end()
        pieces.append(_apply(ln[pos:]))
        out.append("".join(pieces))
    return "\n".join(out), total


def _unlink_in_code(text: str) -> tuple:
    """Flatten wiki links written inside code spans and fenced blocks. (text, n_healed)."""
    return _map_in_code(text, lambda s: _CODE_LINK_RE.subn(r"\1", s))


# A `\uXXXX` escape that survived JSON parsing, i.e. one that was escaped TWICE. Reported
# as *"i get literal ‘ and ’ in titles"*.
#
# The provider hands a tool call's arguments over as a JSON string, so one round of
# `json.loads` is correct and gives back real characters. A model that writes `\\u2019` —
# escaping the backslash as well, a habit from writing JSON inside JSON — parses to the
# six literal characters `’`, which then go to disk, into `title:`, into the title
# map and onto the page. Nothing was malformed at any point: the JSON is valid, the write
# succeeds, the page renders, and the title simply reads "Trump’s Plan" forever.
#
# Decoded to the character the escape names rather than folded to an ASCII quote. The
# author's punctuation is not ours to rewrite — the autolinker already treats ’ and ' as
# the same character for matching (`_esc_flex`), so a curly quote costs nothing, while
# flattening one would make a page's title disagree with the article it came from.
# The leading run of backslashes is consumed WHOLE, and that is not cosmetic. `fm_quote`
# escapes a backslash when it renders a scalar, so a title holding this bug sits on disk as
# `title: "Trump\\u2019s Plan"` — and a pattern matching a single backslash eats the second
# one, leaves the first, and `fm_quote` re-escapes THAT on the next write. `heal_pages`
# runs at startup and after every ingest, so the page would have changed on every pass for
# ever: a cosmetic repair turned into a drift loop, which is strictly worse than the bug it
# was fixing. Found by the idempotence test, which is why that test exists.
_STRAY_ESCAPE_RE = re.compile(r"\\+u([0-9a-fA-F]{4})")


def _decodable_escape(m) -> str:
    """One `\\uXXXX` → its character, or "" where decoding it is not safe.

    Declined, and deliberately left as visible text rather than repaired:

      a lone surrogate   the exact input `_atomic_write`'s errors="replace" exists to
                         absorb. Decoding six harmless characters into a byte that cannot
                         be encoded would turn a cosmetic bug into a lost page.
      a control char     nobody typed one, and `\\u000a` inside a `title:` line would cut
                         the frontmatter in half.
      a space that is
      not a space        `\\u00a0` is a plausible mistake, but a non-breaking space in a
                         title breaks autolink matching INVISIBLY, where the literal
                         escape breaks it visibly. Visible beats invisible.
    """
    ch = chr(int(m.group(1), 16))
    # One test, not two. A separate `0xD800 <= cp <= 0xDFFF` branch sat here first and
    # `mutate.py` reported it MISSED: every surrogate is Unicode category Cs, so
    # `isprintable()` is already False for all of them and no test could tell the branch
    # from its absence. Unreachable belt-and-braces is the same finding the job queue's
    # `_keys[k] == job_id` check produced — delete it and keep the check that fires.
    if not ch.isprintable() or (ch.isspace() and ch != " "):
        return ""
    return ch


def _decode_stray_escapes(text: str) -> tuple:
    """Decode double-escaped `\\uXXXX` sequences in prose. (text, n_decoded).

    **Code is exempt**, through the same walk the autolinker uses. A page explaining JSON
    escapes writes `` `\\u2019` `` on purpose, and a pass that rewrote it would destroy the
    one page in the wiki that is about this, which is the shape of mistake
    `_unlink_in_code` was written to avoid in the other direction.
    """
    if "\\u" not in text:
        return text, 0

    def _sub(s):
        # Counted on the substitutions MADE, never on the matches found. `subn` counts
        # matches, so a declined escape reported a repair that had not happened — and
        # `heal_pages` runs at startup and after every ingest, so a page holding one lone
        # surrogate would have written an identical revision forever. That is the
        # idempotence requirement `normalize_timeline` carries, in a second place.
        n = 0

        def _one(m):
            nonlocal n
            ch = _decodable_escape(m)
            if not ch:
                return m.group(0)
            n += 1
            return ch

        return _STRAY_ESCAPE_RE.sub(_one, s), n

    return _map_outside_code(text, _sub)


def _decode_args(value):
    """`_decode_stray_escapes` over every string in a parsed tool-call argument tree.

    At the parse site rather than in `create_file`, because the escape reaches disk through
    whichever of the five write tools the model happened to call, plus `section`, `date`
    and `text` on the others — one answer in one place, the rule this file keeps relearning.
    """
    if isinstance(value, str):
        return _decode_stray_escapes(value)[0]
    if isinstance(value, list):
        return [_decode_args(v) for v in value]
    if isinstance(value, dict):
        return {k: _decode_args(v) for k, v in value.items()}
    return value


_PATH_SPILL_RE = re.compile(r"^(.*?\.md)(?=[^/]*$).+$", re.DOTALL)


def _repair_path_spill(path: str) -> str:
    """Truncate a tool-call path at its `.md` when the tail is argument spill.

    Observed in production, repeated until a whole day's quota was gone:

        ✗ create_file wiki/entities/berger-montague.md,tags:[ — filename
          'berger-montague.md,tags:[' is not a valid slug.

    The model ran two JSON fields together, so `path` carried the opening of the NEXT
    argument. The JSON itself was valid, so nothing upstream could notice: one string
    came back where two were meant, and `tags` simply went missing.

    **Nothing after `.md` is ever part of a filename this project accepts**, so the
    intended path is not a guess — which makes this principle 1, absorb what is
    unambiguous. The refusal it replaces was locally correct and cost a full round at
    `max_rpm: 1` every time, and the model resent the identical call, so it never
    terminated on its own.

    The repair is accepted **only when the truncated path is one the validator would
    have taken anyway**, so it can never admit something a refusal would have caught —
    a bad slug stays a bad slug and is still refused, with its own path named.
    """
    m = _PATH_SPILL_RE.match(path or "")
    if not m:
        return path
    cand = m.group(1)
    stem = cand.rsplit("/", 1)[-1][:-3]
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", stem):
        return path
    log.warning("tool-call path repaired: %r -> %r (argument spill)", path, cand)
    return cand


def parse_tool_args(tc: dict) -> dict:
    """The one way a tool call's arguments are read, for both agent loops.

    They each had their own `json.loads` line, which is how one of them could have been
    fixed and the other not — and which loop serves a round depends on whether the browser
    is watching, so the bug would have been intermittent and blamed on the model.
    """
    args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
    args = _decode_args(args) if isinstance(args, dict) else args
    # Here rather than in `create_file`, for `_decode_args`'s reason: the spill arrives
    # through whichever of the tools the model happened to call, and every one of them
    # takes a `path`.
    if isinstance(args, dict) and isinstance(args.get("path"), str):
        args["path"] = _repair_path_spill(args["path"])
    return args
# The same thing after the damage is done: a URL with markdown links embedded in it.
# Healed rather than merely prevented, because the pages already carry them and the
# autolinker's own group 1 would otherwise protect the damage forever.
_MANGLED_URL_RE = re.compile(
    r"(?:(?:https?|ftp)://|(?<![\w/.\-])(?:\.{1,2}/)+)"
    r"(?:\[[^\]]*\]\([^)]*\)|[^\s<>()\[\]])*"
    r"\[[^\]]*\]\([^)]*\)"
    r"(?:\[[^\]]*\]\([^)]*\)|[^\s<>()\[\]])*")


def _match_index(body: str):
    """Normalized view of `body` plus a map back to raw offsets.

    Normalization drops markdown link syntax down to its display text and collapses runs
    of whitespace, because that is the gap between what the agent quotes and what is on
    the page: the page says "[Canada](../entities/canada.md) responded" and the agent
    quotes "Canada responded", having reflowed the line as well. Matching the words rather
    than the markup is what makes a quote usable.

    Returns (normalized, raw_at, link_at) where raw_at[i] is the raw offset of normalized
    character i, and link_at[i] is the (start, end) of the whole link that character came
    from, or None. The link span matters when mapping back: a match that begins inside a
    link's display text has to expand to swallow the "[...](...)" whole, or the
    replacement leaves a dangling bracket.
    """
    out, raw_at, link_at = [], [], []
    i, n, prev_space = 0, len(body), False

    def emit(ch, raw_i, link):
        nonlocal prev_space
        if ch.isspace():
            if prev_space:
                return
            ch, prev_space = " ", True
        else:
            prev_space = False
        out.append(ch)
        raw_at.append(raw_i)
        link_at.append(link)

    while i < n:
        m = _MD_LINK_RE.match(body, i)
        if m:
            span = (m.start(), m.end())
            for k, ch in enumerate(m.group(1)):
                emit(ch, m.start(1) + k, span)
            i = m.end()
            continue
        emit(body[i], i, None)
        i += 1
    return "".join(out), raw_at, link_at


def _unlinked_len(text: str) -> int:
    """Length of `text` with markdown link syntax reduced to its display words.

    Size guards compare what is on the page against what the agent sent, and those two
    are not written in the same notation: the page is autolinked, while the agent is
    required to write plain text. At roughly 32 characters of "](../entities/slug.md)"
    per link, a section with seventeen of them carries ~500 characters the agent's
    version cannot have — so a faithful rewrite reads as a 17% cut, and a section with
    enough links can trip a 40% guard without dropping a single word. Measuring both
    sides unlinked compares the prose rather than the markup.
    """
    return len(_MD_LINK_RE.sub(r"\1", text))


# The summary sections. An entity page's Overview and a concept page's Definition do the
# same job — say what the subject IS — and both are the section the model reaches for when
# its material fits nothing else.
_SUMMARY_SECTIONS = ("overview", "definition")

# A sentence that opens by placing itself in time is a news item, not a summary line.
# Deliberately narrow: it must OPEN with the qualifier, and the qualifier must name a month,
# a year or a season. "The 2026 primary season saw…" is not matched, and that is the right
# call — the whole value of this check is in not crying wolf, the bleeding_titles lesson.
_DATED_OPENER_RE = re.compile(
    r"^(?:In|On|As of|By|During|Since|Throughout|Following|Amid)\s+"
    r"(?:the\s+)?(?:early|mid|late)?[- ]?"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|"
    r"December|spring|summer|autumn|fall|winter|\d{1,2}\s+\w+\s+\d{4}|[12]\d{3})\b",
    re.IGNORECASE)
# Years run 1000–2999 rather than 19xx/20xx: "In 1845 Florida was admitted to the Union"
# is bolted on by exactly the same mechanism, and option 4 of the refusal — resend the
# summary rewritten to include it — is the right answer for a historical fact as much as
# for a news item. The cost of the wider pattern is that "In 1000 cases…" opening a
# sentence also trips it, which one round resolves.

# Sentence split. The hard part is not finding boundaries, it is NOT finding them inside
# the abbreviations these pages are full of — "U.S. Senate" split into two "sentences" and
# the second one then opened with a capital, so no heuristic about the FOLLOWING text could
# repair it. The test has to be on what precedes the dot.
#
# The lookbehind is two characters wide, which is fixed, so Python accepts it: a dot
# preceded by a single capital letter is an initialism (U.S., J.D., F.B.I.) and not a
# boundary. The cost is that a sentence genuinely ending in a capital ("…based in the
# USA. Then…") does not split, which is the right way round to be wrong here.
_SENTENCE_SPLIT_RE = re.compile(r"(?<![A-Z]\.)(?<=[.!?])\s+(?=[\"'\[(]?[A-Z])")

# Titles and the like, where the dot is followed by a capitalised NAME — the one shape the
# lookbehind above cannot see, since "Sen." ends in a lowercase letter.
_ABBREV_TAIL_RE = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Sen|Rep|Gov|Pres|Sgt|Lt|Col|Gen|Capt|Rev|Hon|St|Mt|Ft"
    r"|Jr|Sr|vs|etc|al|Inc|Ltd|Co|Corp|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\.$")


def _sentences(text: str) -> "list[str]":
    """Prose split into sentences, with link syntax flattened first.

    Flattened because a link's URL carries dots, slashes and brackets that a splitter reads
    as punctuation, and every one of these pages is autolinked on disk.
    """
    flat = _MD_LINK_RE.sub(r"\1", text)
    out = []
    for part in _SENTENCE_SPLIT_RE.split(flat):
        part = part.strip()
        if not part:
            continue
        if out and _ABBREV_TAIL_RE.search(out[-1]):
            out[-1] += " " + part
        else:
            out.append(part)
    return out


#: Provenance lives under `wiki/` so it is deployed and backed up with the pages it
#: describes — but NOT as `.md`, and that is the whole safety argument. `wiki_pages()` is
#: `root.rglob("*.md")` with one hand-written exclusion for `.history`, and this file
#: already records what a second such directory costs: a page deleted from the wiki leaves
#: a `.history/entities/united.md/` DIRECTORY carrying the page's name, and a tool that
#: forgot to exclude it "found" the deleted page and repaired live links to point inside
#: the history store. An `.ndjson` store is invisible to every `*.md` walker in the project
#: by construction, rather than by an exclusion that N tools must each remember.
_PROVENANCE_DIRNAME = ".provenance"


def _provenance_root() -> "Path":
    """WIKI_DIR/.provenance, resolved at CALL time.

    Never a module constant: `from agent import HISTORY_DIR` binds the VALUE, which is the
    captured-path trap this file documents — and it decided a 404 once.
    """
    return WIKI_DIR / _PROVENANCE_DIRNAME


def _provenance_file(p: "Path") -> "Path":
    rel = p.resolve().relative_to(WIKI_DIR.resolve())
    return _provenance_root() / (rel.as_posix() + ".ndjson")


def _provenance_key(sentence: str) -> str:
    """A sentence's identity, stable across everything the wiki does to it afterwards.

    Links are flattened and whitespace collapsed (`_norm_prose`'s reason exactly — the page
    on disk is autolinked and the agent wrote plain text), case is folded, accents are
    folded, and the remaining non-word characters go. What survives rewording is nothing,
    and no mechanism could survive that; what has to survive is the autolinker running over
    the page after the write, which is the common case and would otherwise break every key
    on the page within the same tool call.
    """
    s = _fold_diacritics(_norm_prose(sentence)).lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16] if s else ""


def _prose_keys(text: str) -> "set[str]":
    """Every sentence key in a page's prose, headings and frontmatter removed first.

    **A heading carries no terminal punctuation, so the splitter glues it onto the first
    sentence of its section**: `_sentences` on a real page yields
    `'# Acme\n\n## Overview\n\nAn older fact.'` as ONE sentence. That is consistent
    between writer and reader while both split the whole page, which is why the record
    looked correct — and it breaks the moment a caller asks about a passage on its own,
    which is the entire interface. It also makes a first-in-section key depend on the
    heading above it, so renaming a section would orphan it.
    """
    body = re.sub(r"^---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL)
    body = re.sub(r"^#{1,6}[ \t].*$", "", body, flags=re.MULTILINE)
    return {k for k in (_provenance_key(s) for s in _sentences(body)) if k}


def _record_provenance(p: "Path", new_text: str, source: str) -> None:
    """Record which source introduced each new sentence on this page. Never raises.

    **"Blame from the beginning of time, moving forward."** The revision stamps already
    name the source of every ingest write, and blame over them is exact — but
    `_HISTORY_KEEP` is 50 revisions per page, so on the pages that need it most the
    revisions that introduced a fact are long gone. This store is the same information
    with the bytes thrown away: a 16-hex key per sentence and the source that first wrote
    it, appended, never pruned. It is tiny next to the revision copies it outlives.

    **A page first seen by this store is BASELINED, not attributed**, and that is the one
    thing it must get right. Recording "every sentence I have not seen before came from the
    source I am ingesting now" would, on its first run over a 500,000-character page,
    falsely attribute four thousand sentences to one article. So the first encounter writes
    every existing key with no source at all, which is the honest claim — this text predates
    the record — and only sentences appearing after that are attributed.

    Append-only NDJSON, because the failure that matters is a partial write: a torn append
    costs one unparseable line that the reader skips, where a rewritten JSON object would
    cost the page's whole history. Ownership goes through `_mkdir_inheriting` for the reason
    everything under `wiki/` does — a level created by root inside a tree the server has to
    keep writing fails silently later.
    """
    try:
        if not source:
            return
        f = _provenance_file(p)
        known, fresh = _read_provenance(p), not f.exists()
        lines = []
        for k in sorted(_prose_keys(new_text)):
            if k in known:
                continue
            known[k] = ""
            # The baseline carries no source: this text predates the record.
            lines.append(json.dumps({"k": k, "s": "" if fresh else source},
                                    separators=(",", ":")))
        if not lines:
            return
        _mkdir_inheriting(f.parent)
        with f.open("a", encoding="utf-8", errors="replace") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception as e:                       # never fail a write to record it
        log.debug("provenance: %s: %s", p, e)


def _read_provenance(p: "Path") -> dict:
    """{sentence key: source slug} for one page. A key with an empty value is baseline —
    present before the record began, origin genuinely unknown rather than unrecorded."""
    out: dict = {}
    try:
        f = _provenance_file(p)
        if not f.exists():
            return out
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue                          # a torn append costs one line
            k = d.get("k")
            # First writer wins: a sentence deleted and reintroduced by a later source was
            # still first said by the earlier one, and the earlier claim is the true one.
            if k and k not in out:
                out[k] = d.get("s") or ""
    except OSError as e:
        log.debug("provenance: read %s: %s", p, e)
    return out


def cite_sources(path: str, sources: "list[str]") -> dict:
    """Add source pages to a page's `sources:` frontmatter, without rewriting the page.

    Asked for while citing facts moved onto a topic page: *"adding three sources to the
    midterms page means sending all 13,000 characters again."* And on a big page it is
    worse than wasteful — a whole-page write of `donald-trump.md` times out, because
    `_autolink` runs over 500,000 characters against 20,000 titles.

    **This does not autolink, and that is the point rather than an omission.** The body is
    not touched: only the frontmatter list and the `## Sources` block rendered from it,
    which carries its own links already. So the cost is one read and one write regardless
    of page size — which is also the answer to "every edit to this page looks like a
    failure" for this particular edit.

    **Additive only.** `_merge_sources_field` exists because the LLM must never be able to
    shrink this list, and that reasoning does not change for a curation client: a source is
    evidence that something was folded in, and removing one rewrites what the page claims
    to rest on. Un-citing is a page edit, deliberately.

    **A source must EXIST to be cited.** The whole purpose of asking which source a passage
    came from is to avoid guessing one into frontmatter, so a slug naming no page is
    refused rather than written — a dead citation is worse than a missing one, because it
    reads as provenance.
    """
    out = {"path": path, "added": [], "already": [], "refused": []}
    p = REPO_ROOT / path
    if not p.is_file():
        out["error"] = f"no page at {path}"
        return out
    why = immutable_page_reason(p)
    if why:
        out["error"] = why
        return out

    content = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^sources:\s*\[([^\]]*)\]", content, re.MULTILINE)
    existing: "list[str]" = []
    if m and m.group(1).strip():
        for s in m.group(1).split(","):
            s = s.strip().strip('"').strip("'")
            if s and s not in existing:
                existing.append(s)

    for raw in sources or []:
        rel = (raw or "").strip().lstrip("/")
        if rel.startswith("wiki/"):
            rel = rel[5:]
        if not rel.endswith(".md"):
            rel += ".md"
        if not rel.startswith("sources/"):
            rel = f"sources/{PurePosixPath(rel).name}"
        if not (WIKI_DIR / rel).is_file():
            out["refused"].append({"source": rel, "why": "no such source page"})
            continue
        if rel in existing:
            out["already"].append(rel)
            continue
        existing.append(rel)
        out["added"].append(rel)

    if not out["added"]:
        return out
    merged = ", ".join(f'"{s}"' for s in existing)
    new = _set_fm_field(content, "sources", f"sources: [{merged}]")
    new = _inject_sources_section(new, p)
    with write_reason("cite"):
        _atomic_write(p, new)
    out["sources"] = existing
    out["revert"] = f"/wiki/{p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()}/history"
    return out


def which_source(path: str, passage: str) -> dict:
    """Which source a passage on a page came from — three routes, best evidence first.

    Asked for by a curation client moving text between pages: *"for a few facts I moved, I
    couldn't tell which of the Trump page's 731 sources they came from… I'd rather tell you
    than guess which ones they are."* Guessing is the one thing that must not happen —
    `sources:` frontmatter is what a later reader trusts — so every answer here carries how
    it was reached, and "unknown" is a real answer.

    1. **The provenance record** (`_read_provenance`): exact, permanent, and the reason it
       exists. Answers nothing about text written before the record began, which it says
       rather than guessing.
    2. **Revision blame**: also exact, and bounded by `_HISTORY_KEEP` to the last 50 writes.
       The off-by-one is the trap and is verified rather than reasoned about — revision
       `R_i` holds the content from BEFORE the write at `T_i`, so the write that INTRODUCED
       a passage is stamped on the revision immediately **below** the first one whose
       content contains it. Taking the stamp off the matching revision itself names the
       NEXT source along, which would be wrong on every row.
    3. **The source pages' own claims**: a suggestion, not a finding, and labelled so. Each
       `wiki/sources/` page holds the claims drawn from one article, so a distinctive phrase
       usually sits in the page that reported it — but the wording there is the ingesting
       model's paraphrase, so a match is evidence and not proof. This is the only route
       that works at any age, because source pages are immutable and never pruned.

    **Blame the page the text was written ON, not the page it was moved to.** A passage
    carried to another page by a curation write was created there by `mcp-rewrite`, which
    names no source; its provenance is on the original.
    """
    out = {"path": path, "passage": passage[:200], "source": "", "how": "", "candidates": []}
    p = REPO_ROOT / path
    if not p.is_file():
        out["how"] = "no such page"
        return out
    key = _provenance_key(passage)

    rec = _read_provenance(p).get(key)
    if rec:
        out["source"] = f"wiki/sources/{rec}.md"
        out["how"] = "provenance record (exact)"
        return out
    baselined = rec == ""      # present in the record, with no source: predates it

    # Route 2. Oldest first, so "the first revision containing it" is the first hit.
    try:
        _d = HISTORY_DIR / p.resolve().relative_to(WIKI_DIR.resolve())
        revs = sorted(_d.glob("*.md")) if _d.is_dir() else []
    except (OSError, ValueError):
        revs = []
    prev = None
    for r in revs:
        try:
            body = r.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if key in _prose_keys(body):
            if prev is None:
                # The passage is already in the OLDEST kept revision, so the write that
                # introduced it has been pruned. Saying "unknown" is the honest answer;
                # naming this revision's source would name whoever wrote NEXT.
                out["how"] = ("introduced before the oldest kept revision — pruned "
                              f"({len(revs)} kept, _HISTORY_KEEP={_HISTORY_KEEP})")
                break
            _ts, _why, _src, _tool = _parse_revision_stem(prev.stem)
            if _src:
                out["source"] = f"wiki/sources/{_src}.md"
                out["how"] = "revision blame (exact)"
                return out
            out["how"] = f"introduced by a '{_why or 'unlabelled'}' write, which names no source"
            break
        prev = r
    else:
        # In the live page but in no revision: introduced by the newest write, whose stamp
        # is on the newest revision.
        #
        # **The presence test is the guard, not a formality.** The first version inferred
        # this branch from the loop finding nothing, which attributes to the newest source
        # whenever a match fails for ANY reason — including the heading-splitting bug above.
        # It answered a baselined sentence with a confident "revision blame (exact)" naming
        # the wrong article, which is the one outcome this whole function exists to avoid:
        # a guess wearing the label of a finding. Nothing is attributed now unless the
        # passage has actually been located in the live page.
        _live = key in _prose_keys(p.read_text(encoding="utf-8", errors="replace"))
        if revs and _live:
            _ts, _why, _src, _tool = _parse_revision_stem(revs[-1].stem)
            if _src:
                out["source"] = f"wiki/sources/{_src}.md"
                out["how"] = "revision blame (exact, newest write)"
                return out

    if not out["how"]:
        out["how"] = ("this passage is not on that page — check the wording, and blame the "
                      "page the text was written ON rather than one it was moved to")
    if baselined:
        out["how"] = "predates the provenance record — origin genuinely unrecorded"

    # Route 3, always offered when the exact routes come up empty.
    words = [w for w in re.findall(r"[\w'\u2019-]+", _norm_prose(passage)) if len(w) > 3]
    if words:
        q = " ".join(sorted(words, key=len, reverse=True)[:6]) + " in:sources"
        try:
            hits = search_wiki_core(q, WIKI_DIR).get("results", [])[:5]
        except Exception:
            hits = []
        # `rel` is the wiki-relative string every tool here speaks; `path` is an absolute
        # Path, which is the server's own filesystem layout and not JSON either.
        out["candidates"] = [{"page": h.get("rel", ""), "score": h.get("score", 0)}
                             for h in hits]
        out["search"] = q
        out["candidates_are"] = ("a SUGGESTION from the source pages' own claims, not a "
                                 "finding — confirm the phrase is really there before "
                                 "citing one")
    return out


def _norm_prose(text: str) -> str:
    """Prose with links flattened and whitespace collapsed — for comparing two versions of
    a section that were written in different notations. The page on disk is autolinked and
    what the agent sends is plain text, so a byte comparison says 'changed' for a section
    nobody touched."""
    return " ".join(_MD_LINK_RE.sub(r"\1", text).split())


def _accreted_dated_sentences(section: str, old_text: str, new_text: str) -> "list[str]":
    """The dated news sentences an edit BOLTS ON to a summary section, or [].

    This is the other half of the shrink guard, and the failure it catches is the one that
    guard's own comment already names — "the pile the wiki is not supposed to become".
    Shrinking a section is caught; growing it by one unrelated sentence per ingest never
    was, and that is how a page's Overview stops being an overview:

        Florida is a U.S. state located in the southeastern region. In August 2026,
        housing market data showed typical home values at $375,470… In 2026, amid
        nationwide redistricting battles… As of October 2026, the state is also battling
        a significant dengue outbreak… In October 2026, state officials announced that
        Florida would discontinue the use of Flock Safety…

    Measured on that page: one paragraph, seven sentences, 1,723 characters, 18 links, and
    only the FIRST sentence is about Florida. The other six are six different articles,
    each appended by the ingest that read it, four of them opening with a date. Nothing
    was malformed and no guard fired — every individual write was a legitimate-looking
    addition to a section that permits additions.

    Two conditions, and both are needed. **The old text must survive verbatim**, which is
    the accretion signature: a genuine Overview revision rewrites the summary to account
    for the new material, so the old text does NOT come through unchanged. And **the added
    text must open a sentence with a date**, which is what distinguishes a news item from
    a summary line. Either alone is ordinary editing.

    Returns the offending sentences so the refusal can quote them — a refusal that names
    the text it is talking about is one the model can act on.
    """
    if _norm_heading(section) not in _SUMMARY_SECTIONS:
        return []
    old_norm, new_norm = _norm_prose(old_text), _norm_prose(new_text)
    if not old_norm or old_norm not in new_norm or len(new_norm) <= len(old_norm):
        return []
    added = (new_norm.split(old_norm, 1)[0] + " " +
             new_norm.split(old_norm, 1)[1]).strip()
    return [s for s in _sentences(added) if _DATED_OPENER_RE.match(s)]


def _section_ratchet_refusal(path: str, section: str, cmp_len: int,
                             body: str, title: str) -> str:
    """Why this append would leave the section beyond repair, as a refusal naming the moves.

    **The guards bounded how many sections a page gains and how a summary grows, and
    nothing bounded how big one ordinary section gets.** Measured on a live
    `donald-trump.md`: 500,000 characters, with "Key Policies & Actions (2026)" at 148,000
    and "Second Presidential Term" at 94,000 — 73% of the page in two sections, each a pile
    of bolded one-paragraph news items in no particular order. `_new_section_budget` never
    fired because no new section was being created, and `_accreted_dated_sentences` never
    fired because neither is a summary section. Every individual write was a small, legal
    addition to a section that permits additions.

    **The cap is not a size limit, it is the RATCHET condition stated as a precondition.**
    This file already documents the trap: past the rewrite budget `update_section` refuses
    the shrink, `allow_shrink` needs the section re-emitted whole and it exceeds the output
    budget, `update_file` is steered to the section tools far below that size — and
    `append_section` still works. So the guards do not merely fail to stop this; past a
    certain size they make growth the ONLY legal operation, and every future ingest can add
    while none can ever consolidate. `page_report.py` reports that state and says plainly
    that it **cannot be repaired by the agent at any cost**. The invariant worth holding is
    therefore the one that keeps the repair reachable: *a section must stay rewritable by
    the tools that maintain it.* The threshold is `_section_rewritable`, the same rule three
    other places already ask, rather than a fourth constant to drift.

    **Only the append path is capped, and `update_section` deliberately is not.** A write
    that lands over the cap by the update path is usually the REPAIR rather than the damage
    — consolidating 148,000 characters down to 40,000 is exactly the move this exists to
    make possible, and refusing it would block the fix while leaving the pile. That path is
    also self-limiting in a way appending is not: it re-emits the whole section, so it is
    bounded by the output budget at roughly twice this cap, and it is one deliberate write
    rather than accretion thirty ingests deep.

    Principle 4: the refusal names calls, and which one fits depends on what the material
    is. `add_timeline_entry` is named first when the page has a Timeline, because it is the
    one tool here that is not bounded by the model's output budget at all — it re-sorts and
    re-renders the section in Python, so it keeps working at any size.
    """
    _names = [n for _lvl, n in _page_section_names(body, title)]
    _has_timeline = any(_norm_heading(n) == _norm_heading("Timeline") for n in _names)
    _others = [n for n in _names if _norm_heading(n) != _norm_heading(section)]

    moves = []
    if _has_timeline:
        moves.append("add_timeline_entry(path, date, text) — dated material belongs there, "
                     "and that tool is not limited by this budget: it re-renders the "
                     "section itself, at any size")
    moves.append(
        f"create_file for a page of this subject's own — the event, policy or dispute this "
        f"paragraph is actually about — and write the detail there. A page is the only "
        f"thing this wiki can LINK, so a subject with its own page is reachable from every "
        f"page that mentions it, for ever; a paragraph buried in a 148,000-character "
        f"section is reachable from nowhere. Ask whether {title!r} is the SUBJECT of what "
        f"happened or a PARTICIPANT in it.")
    if _others:
        moves.append(f"update_section for a smaller section that already covers this: "
                     f"{', '.join(_others[:12])}")

    return (
        f"Error: append_section refused — '{section}' in {path} is already "
        f"{cmp_len:,} characters of prose (links discounted), and adding to it would leave "
        f"it past the point where ANY tool can consolidate it.\n\n"
        f"This is not a style note. Past this size update_section refuses to shrink it, "
        f"allow_shrink needs the whole section re-emitted and it exceeds your output "
        f"budget, and update_file is steered to the section tools well below it — so "
        f"appending becomes the only legal operation and the section can never be tidied "
        f"again, by you or by any later ingest. Do not retry this call; nothing about it "
        f"will succeed.\n\n"
        + "\n".join(f"{i}. {m}" for i, m in enumerate(moves, 1))
        + "\n\nThe text is not wasted — it belongs in one of those places, not here.")


def _summary_accretion_refusal(tool: str, path: str, section: str,
                               dated: "list[str]", others: "list[str]") -> str:
    """One refusal, shared by update_section and append_section so they cannot disagree
    about what a summary section is for.

    Principle 4: name the move, not the constraint. There are four, and which one fits
    depends on something only the model knows — whether this fact is a standing feature of
    the subject, one entry in a sequence, a story of its own, or genuinely summary material
    — so all four are named and the text is explicitly not thrown away.

    **Two things this got wrong on its first live ingest, both visible in one log.**

    The agent met this refusal on `pete-ricketts.md` and **resent the identical call twice
    more**, costing three rounds at the `max_rpm: 1` pacing before it tried anything else.
    Four named moves were not enough on their own, because nothing in the reply changed
    between attempts — and a model that reads a refusal as "that didn't go through" will
    try again. The second and later refusals for the same section therefore say outright
    that this exact call has already been refused and will not succeed, and drop the menu
    for the one move that always works.

    And option 1 steered it straight into ANOTHER guard: told to name a section for the
    subject it chose `'2026 Senate Campaign'`, which the date-in-heading rule refuses. That
    is principle 4's documented worst case — renaming one violation into another — and it
    is near-certain here rather than unlucky, because the material is dated by definition,
    so the obvious name carries its year. Option 1 now says so.
    """
    _quoted = "\n".join(f"  • {s[:110]}{'…' if len(s) > 110 else ''}" for s in dated[:3])
    _elsewhere = (f"\n\nThe page's other sections: {', '.join(others)}."
                  if others else "")
    # Count per (page, section): the same page's OTHER section is a fresh problem, and a
    # different page entirely certainly is.
    try:
        _seen = _ctx()._summary_refusals
        _key = f"{path}§{_norm_heading(section)}"
        _seen[_key] = _seen.get(_key, 0) + 1
        _n = _seen[_key]
    except Exception:
        _n = 1

    if _n > 1:
        return (
            f"Error: {tool} refused AGAIN — this is refusal {_n} for '{section}' in "
            f"{path}, for the same reason. Sending it again will be refused again. "
            f"Stop sending this call.\n\n"
            f"Do this instead, now:\n\n"
            f"    append_section(path='{path}', section='<name>', text='<your sentence>')\n\n"
            f"where <name> describes the SUBJECT. A year may be part of it when the "
            f"year is part of the event's NAME — '2026 Senate Campaign' is fine, and is "
            f"better than 'Senate Campaign', which cannot hold two of them. What IS "
            f"refused is a date used as a qualifier on a standing topic ('Fiscal "
            f"Challenges (2026)', which is silently shortened) and a recency heading "
            f"('Recent Developments'), which nothing ever revises.\n\n"
            f"That call creates the section and always succeeds on a page that has no "
            f"heading of that name. Your text is not wasted."
            f"{_elsewhere}"
        )

    return (
        f"Error: {tool} refused — this adds a dated news sentence to '{section}' without "
        f"revising it. {'That sentence is' if len(dated) == 1 else 'Those sentences are'} "
        f"below:\n\n{_quoted}\n\n"
        f"A summary section says what the subject IS. It is rewritten to account for new "
        f"material, never used as the place to put a fact that fits nowhere else — do that "
        f"once per ingest and it becomes a list of unrelated headlines in one paragraph, "
        f"which is what this page is becoming.\n\n"
        f"Do NOT resend this call — it will be refused again. Your text is not wasted; "
        f"pick the one that fits, in this order:\n"
        f"  1. It is one entry in an unfolding sequence → add_timeline_entry(path, date, "
        f"text) if this page has a Timeline. Dated material is a timeline entry by "
        f"default; the dates in the sentences above are the signal.\n"
        f"  2. It is a story in its own right → create_file for a page about THAT, and "
        f"leave one sentence here pointing at it. **Not only slow-burning events** — a "
        f"remark, a raid, a resignation, a verdict, an order signed all qualify. If this "
        f"page is a PARTICIPANT in what happened rather than the subject of it, the event "
        f"wants its own page: that is the only thing the autolinker can link, so a page is "
        f"found everywhere it is mentioned, while a section is remembered only here.\n"
        f"  3. It genuinely belongs in the summary → resend {section!r} REWRITTEN — the "
        f"existing text reworded to account for this fact, not the existing text with "
        f"your sentence added to the end. That is what was just refused.\n"
        f"  4. **Last resort**, and only if the material is a STANDING feature of the "
        f"subject that the page has no section for → append_section(path, "
        f"section='<a name for that subject>', text=…). One article should not need "
        f"several new sections: an observed ingest created eleven, and a page with a "
        f"section per news item is the pile this guard exists to prevent — the third new "
        f"section this session creates on one page is REFUSED, so spend it carefully. "
        f"The name must describe the subject; a year belongs in it only when the year is "
        f"part of the event's name ('2026 Senate Campaign' is fine and beats 'Senate "
        f"Campaign', which cannot hold two), never as a qualifier on a standing topic, "
        f"and never 'Recent'/'Latest'/'Current' — those are refused and cost a round."
        f"{_elsewhere}"
    )


def _normalize_quote(s: str) -> str:
    """The same normalization applied to what the agent quoted."""
    return re.sub(r"\s+", " ", _MD_LINK_RE.sub(r"\1", s)).strip()


def _find_quote(body: str, quote: str) -> "list[tuple[int, int]]":
    """Raw (start, end) spans of `body` matching `quote`. Exact first, then normalized."""
    spans = []
    start = 0
    while (k := body.find(quote, start)) != -1:
        spans.append((k, k + len(quote)))
        start = k + 1
    if spans:
        return spans

    needle = _normalize_quote(quote)
    if not needle:
        return []
    norm, raw_at, link_at = _match_index(body)
    start = 0
    while (k := norm.find(needle, start)) != -1:
        s_raw = raw_at[k]
        e_raw = raw_at[k + len(needle) - 1] + 1
        if link_at[k]:                      # began inside a link — take the whole link
            s_raw = min(s_raw, link_at[k][0])
        if link_at[k + len(needle) - 1]:    # ended inside one — likewise
            e_raw = max(e_raw, link_at[k + len(needle) - 1][1])
        spans.append((s_raw, e_raw))
        start = k + 1
    return spans


def _replace_text(args: dict) -> str:
    """Replace one exactly-quoted passage on a page, leaving everything else alone.

    The tool for a section too large to re-emit. update_section requires the model to
    reproduce the whole section, and on a 14K section a weaker model paraphrases instead
    — which the shrink guard correctly refuses, leaving no call that succeeds and the page
    unedited. Quoting the sentence to change costs a few hundred characters instead of
    fourteen thousand, and it merges in place, so it stays a synthesis rather than the
    running list append_section would produce.

    Uniqueness is the contract. A quote matching nothing, or matching twice, is refused
    rather than guessed at — so a model that cannot reproduce the text fails loudly and
    writes nothing, where the same failure through update_section silently shortens the
    page. Whitespace and link markup are ignored when matching, since the agent reflows
    what it quotes and routinely drops the links the autolinker added.
    """
    import datetime as _dt
    path = args.get("path", "")
    old  = args.get("old_text") or ""
    new  = args.get("new_text")
    if not path or not old or new is None:
        return ('Error: replace_text requires "path", "old_text" (a passage quoted exactly '
                'from the page) and "new_text" (what to put in its place; "" to delete it).')
    p, err = _section_guard(path)
    if err:
        return err
    if old == new:
        return "Error: replace_text — old_text and new_text are identical, nothing to do."

    content = p.read_text(encoding="utf-8", errors="replace")
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_m.group(1), content[fm_m.end():]) if fm_m else ("", content)

    spans = _find_quote(body, old)
    if not spans:
        return (
            f"Error: replace_text — that passage is not on {path}. Whitespace and link "
            f"markup are already ignored when matching, so this means the wording differs. "
            f"Call read_section(path, section) for the section you mean and quote from what "
            f"it returns, character for character."
        )
    if len(spans) > 1:
        return (
            f"Error: replace_text — that passage appears {len(spans)} times on {path}, so "
            f"it is ambiguous which one you mean. Extend old_text with the sentence before "
            f"or after it until the quote is unique, then call again."
        )

    start, end = spans[0]
    new_body = body[:start] + new + body[end:]

    # Same rule as everywhere else, and the same delta test: only duplicates this edit
    # introduces, so a page already carrying a pair stays editable.
    _dupes = [d for d in _heading_dupes(new_body)
              if _norm_heading(d) not in {_norm_heading(x) for x in _heading_dupes(body)}]
    if _dupes:
        return (
            f"Error: replace_text refused — this would give the page a second copy of "
            f"{', '.join(repr(d) for d in _dupes)}. Leave the heading out of the "
            f"replacement text; to change what is under it, call update_section on "
            f"{_dupes[0]!r}, or append_section to add to it."
        )

    _title = _fm_title(frontmatter)
    new_body, _renamed, _collided = _absorb_date_qualifiers(new_body, body, _title)
    for _before, _after in _renamed:
        log.info("replace_text: %s — dropped the date qualifier from '%s', now '%s'",
                 path, _before, _after)
    _bad = [b for b in _bad_headings(new_body, _title)
            if _norm_heading(b[0]) not in {_norm_heading(x[0])
                                           for x in _bad_headings(body, _title)}]
    if _bad:
        return _bad_heading_error("replace_text", _bad, _title, _collided)

    new_content = frontmatter + new_body
    if not new_content.endswith("\n"):
        new_content += "\n"
    new_content = _set_fm_field(new_content, "updated", f"updated: {_dt.date.today().isoformat()}")
    if p.parent.name in ("entities", "concepts", "synthesis"):
        new_content = _merge_sources_field(new_content, p)
    new_content = normalize_timeline(new_content)
    new_content = _inject_sources_section(new_content, p)

    wiki_rel = str(p.relative_to(WIKI_DIR))
    if wiki_rel not in _ctx()._session_entity_pages and wiki_rel not in _ctx()._session_updated_pages:
        _ctx()._session_updated_pages.append(wiki_rel)
    # As with update_section: the page no longer matches what this session read in full,
    # so a later whole-file update_file built from that read would undo this.
    _ctx()._session_stale_pages.add(wiki_rel)
    # CAS on `content`, read at the top: this rebuilds the WHOLE page from that read, so
    # if anything wrote in between, the passage offsets no longer describe this file and
    # writing would silently revert that other write. The window is microseconds rather
    # than the autolinker's ninety seconds, which is why this was never the reported
    # symptom — but an edit arriving while an INGEST writes the same page is the same race,
    # and refusing is the only answer that cannot lose somebody's text.
    try:
        _atomic_write(p, new_content, expect=content)
    except StaleWriteError as e:
        return (f"Not replaced — {e}. Nothing was written and nothing was lost. Read the "
                f"passage again and resend: another write to this page landed between your "
                f"read and this call, so the text around it may have moved.")
    _autolink_now(p)
    log.info("replace_text: %s (%d -> %d chars, page now %d bytes)",
             path, end - start, len(new), len(new_content))
    return (f"Replaced {end - start} chars with {len(new)} in {path} "
            f"(page now {len(new_content)} bytes).")


def _update_section(args: dict) -> str:
    """Replace the contents of one section, leaving the rest of the page untouched.

    This is the tool that keeps ingest a synthesis rather than a changelog on pages too
    large to rewrite whole. update_file forces re-emitting every character, which stops
    working past ~35-40K chars; append_section avoids that but only ever adds, so a page
    accumulates paragraphs instead of being rewritten. Rewriting a single section is
    bounded enough to always fit and still merges new information into existing prose.
    """
    import datetime as _dt
    path    = args.get("path", "")
    section = (args.get("section") or "").strip()
    new_text = (args.get("content") or "").strip()
    if not path or not section or not new_text:
        return ('Error: update_section requires "path", "section" and "content" — content '
                "being only the text that goes under that one heading, without the heading "
                "line and without any other section.")
    p, err = _section_guard(path)
    if err:
        return err
    if section.strip().lower() == "sources":
        return ("Error: refused — the ## Sources section is generated from the sources: "
                "frontmatter and must not be edited.")

    content = p.read_text(encoding="utf-8", errors="replace")
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_m.group(1), content[fm_m.end():]) if fm_m else ("", content)
    found = _find_section(body, section)
    if not found:
        # The page's shape, with each section's opening, rather than a bare list of names.
        # Two costs this removes, both seen in a single live ingest: the list was built
        # from a raw findall, so a page whose H1 is "Donald Trump" offered "Donald Trump"
        # as a section; and 736 pages have no Overview, so the schema-correct first guess
        # misses, and a name-only reply sends the agent back for a second read before it
        # can write. With the openings included it can pick AND compose in one round.
        _t = _fm_title(content)
        _digest = _page_outline(body, _t, preview=_OUTLINE_PREVIEW)
        heads = [n for _, n in _page_section_names(body, _t)]
        return (f"Error: {path} has no section '{section}'.\n\n{_digest}\n\n"
                f"Pick the one this material belongs to and call update_section on it, or "
                f"append_section to add a new section. Do not re-read the page first — its "
                f"sections are above.")
    heading, start, end = found
    old_text = body[start:end].strip()

    # Same reasoning as update_file's read-before-write rule, scoped to the section: a
    # rewrite composed without seeing the current text would silently discard it. Hand the
    # section back in the refusal so the retry costs no extra round-trip.
    #
    # Reading the WHOLE page satisfies this too — it is strictly more context than
    # read_section gives, and is the better way to work when the page is small enough to
    # read: only then can the agent tell that a fact already appears under some other
    # heading. Requiring a per-section read even after a full read would punish the
    # better behaviour with a pointless refusal.
    wiki_rel = str(p.relative_to(WIKI_DIR))
    _full_len = len(_strip_system_fm_fields(content))
    _read_whole = _ctx()._session_read_coverage.get(wiki_rel, 0) >= _full_len
    if not _read_whole and (wiki_rel, section.strip().lower()) not in _ctx()._session_read_sections:
        _ctx()._session_read_sections.add((wiki_rel, section.strip().lower()))
        # Worded like update_file's and create_file's equivalents on purpose, down to the
        # "do NOT" clause and the delimiters. This one lacked both, and the difference
        # showed: an observed ingest was refused here, was handed the section text, and
        # called read_section for it anyway — a whole round, and a pacing window, to
        # fetch what it was already holding. Handing the content back is only half the
        # job; the refusal also has to rule out the detour, or the model takes it.
        # Name the page's OTHER sections too. The model reaches update_section without
        # reading, because LOBOTOMY.md's entity template guarantees an ## Overview and
        # guessing that name is right nearly always — which is fine for the name and
        # nothing else. A page that has been through a few years of ingests grows
        # sections the template never mentions, and handing back only the guessed one
        # leaves the model certain it has seen the page.
        #
        # The asymmetry this removes: a guess that MISSES already gets the full section
        # list ("Pick the one this material belongs to"), so a wrong guess about a page
        # with no Overview is self-correcting. A guess that HITS got the section body and
        # nothing else, so material that belonged under "Sanctions and the Oil Sector"
        # was merged into Overview with nothing to notice. The hit is the common case,
        # so the quiet failure was the common one.
        #
        # Names only, no sizes or previews — the body is already in this reply, and the
        # point is to show that somewhere better might exist, not to re-serve the page.
        # If the page is small enough that read_file would have handed over the WHOLE
        # thing, hand over the whole thing. The refusal was stingier than the tool it is
        # standing in for: same session, same page, one answer from read_file and a
        # narrower one from here.
        #
        # This adds no context the agent could not already have. A diligent model calls
        # read_file, receives the entire page, and only then calls update_section — the
        # same bytes, plus a round. Handing the page back makes the correct path free
        # rather than making the guess cheap.
        #
        # And it is what stops the SAME page being refused once per section. An observed
        # 58-page ingest paid one refusal per page — guess Overview, be refused, resend
        # Overview — and a page needing three sections paid three. Full coverage is
        # credited here, so every later write to this page goes straight through, and
        # update_file becomes legitimately reachable: the agent really has seen all of it.
        #
        # The threshold is _WIKI_READ_LIMIT and not a new constant, so there is one rule
        # rather than two that can disagree: over the limit read_file gives an outline and
        # read_section gives one section, and this refusal matches that.
        if _full_len <= _WIKI_READ_LIMIT:
            _whole = _strip_system_fm_fields(content)
            # Drop the auto-generated ## Sources section. It is rendered from the
            # sources: frontmatter that is in this same payload, LOBOTOMY.md forbids
            # writing it by hand, and on a small page it can be half the bytes. Coverage
            # is still credited in full: _inject_sources_section rewrites that section on
            # every write, so nothing the agent has not seen can be lost by it.
            _whole = re.split(r"^##[ \t]+Sources[ \t]*$", _whole, maxsplit=1,
                              flags=re.MULTILINE)[0].rstrip() + "\n"
            _cov = _ctx()._session_read_coverage
            _cov[wiki_rel] = max(_cov.get(wiki_rel, 0), _full_len)
            _ctx()._session_read_pages.add(wiki_rel)
            _ctx()._session_stale_pages.discard(wiki_rel)
            _ctx()._session_read_sections.update(
                (wiki_rel, n.lower())
                for _lvl, n in _page_section_names(body, _fm_title(frontmatter)))
            log.info("update_section: %s '%s' unread — page is %d chars, handing back the "
                     "whole page and crediting full read coverage", path, section, _full_len)
            return (
                f"Error: update_section refused — you had not read '{section}' in {path} "
                f"this session, so your rewrite would discard what is there.\n\n"
                f"The WHOLE PAGE is below and is now marked as read — every section of it, "
                f"not just '{section}'. Put your material in the section it actually "
                f"belongs to, which may not be the one you guessed, then call "
                f"update_section again — do NOT call read_file or read_section first. "
                f"Further writes to this page will not be refused.\n\n"
                f"**You composed that draft without the page in front of you.** REVISE it "
                f"against the text below — it may already say what you were about to add, "
                f"or say it better, or belong in a different section. Resending the same "
                f"content unchanged is the one response that wastes the text you are being "
                f"handed.\n\n"
                f'<file path="{path}">\n{_whole}</file>'
            )

        _others = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))
                   if _norm_heading(n) != _norm_heading(section)]
        _elsewhere = (
            f"\n\nThe page's other sections: {', '.join(_others)}. If this material "
            f"belongs in one of those instead, call update_section on that one — you have "
            f"the list, so do not re-read the page to find it."
        ) if _others else ""
        # The section itself may be too long to quote — see _section_handback, which is
        # shared with read_section so capping one door cannot leave the other open. The
        # advice has to follow the payload: telling the model to MERGE into text it has
        # not been given is principle 4's worst case, a refusal naming a move that cannot
        # be made. Above the cap the handback names append_section and so does this.
        _quoted = _section_rewritable(_unlinked_len(old_text))
        _how = (
            "Its current content is below, and is now marked as read. Merge your changes "
            "into it and call update_section again — do NOT call read_section first.\n\n"
            "**You composed that draft without this text in front of you.** MERGE, do not "
            "replace: the section may already say what you were about to add. Resending "
            "the same content unchanged is the one response that wastes what you are "
            "being handed."
        ) if _quoted else (
            "This section is too long to quote back or to rewrite whole — its shape is "
            "below and it is now marked as read, so do NOT call read_section on it: that "
            "returns this same outline. Use append_section with only your new material, "
            "as the note below says."
        )
        return (
            f"Error: update_section refused — you had not read '{section}' in {path} this "
            f"session, so your rewrite would discard what is there.\n\n"
            f"{_how}\n\n"
            f'<section path="{path}" name="{section}">\n'
            f'{_section_handback(path, section, heading, old_text)}\n</section>'
            f"{_elsewhere}"
        )
    _old_cmp, _new_cmp = _unlinked_len(old_text), _unlinked_len(new_text)
    # allow_shrink is how a deliberate reduction gets through. Consolidating a page IS
    # shrinkage — moving a duplicated point out of one section and into another makes the
    # first one smaller — so without an opt-out the section tools cannot clean a page up
    # at all, and the whole-page tool is steered away above half the output budget. The
    # flag is off by default because the guard's real job is catching an ingest that
    # silently condensed a page it was supposed to add to, and that is never deliberate.
    _allow_shrink = str(args.get("allow_shrink", "")).strip().lower() in ("true", "1", "yes")
    if _allow_shrink and _old_cmp >= 800 and _new_cmp < _old_cmp * 0.6:
        log.info("update_section: %s '%s' shrinking %d -> %d chars of prose (allow_shrink)",
                 path, section, _old_cmp, _new_cmp)
    if not _allow_shrink and _old_cmp >= 800 and _new_cmp < _old_cmp * 0.6:
        _pct = 100 - int(_new_cmp / _old_cmp * 100)
        log.warning("update_section: refused %s '%s' — would shrink %d%% (%d -> %d chars of prose)",
                    path, section, _pct, _old_cmp, _new_cmp)
        # Two different situations, and one answer does not serve both.
        #
        # A section the model can reproduce should be merged, and the reason it failed is
        # usually that it no longer has the text — read_file truncated, or the read is
        # thousands of tokens back. Handing the section back with the refusal turns "try
        # again" into something it can actually do, the same trick the read-before-write
        # refusals use.
        #
        # A section too long to re-emit is a different problem: handing it back is
        # expensive and it still cannot reproduce it, so append_section is the only move
        # that succeeds. Offering that for a 3K section instead — as this did — is how an
        # Obama page with a perfectly reproducible 3,078-char Overview got a paragraph
        # bolted onto the end rather than merged, which is the pile the wiki is not
        # supposed to become. The line between the two is drawn from the model's own
        # output budget: a section that is a small fraction of what it can emit in one
        # response is one it can be expected to reproduce.
        _budget_chars = output_budget_chars()
        if _old_cmp <= _budget_chars // 8:
            return (
                f"Error: update_section refused — this would cut '{section}' by {_pct}% "
                f"({_old_cmp} chars of prose now, {_new_cmp} in what you sent; links are "
                f"discounted). Folding in a new source should preserve what is already "
                f"there.\n\n"
                f"This section is short enough to resend in full, so do that rather than "
                f"appending: below is exactly what is on the page now. Merge your new "
                f"material into THIS text — keep every existing claim — and call "
                f"update_section again.\n\n"
                f"If you are deliberately reorganizing this page and this text is moving "
                f"to another section, pass allow_shrink=true — but write it to its new "
                f"home FIRST, or it is gone.\n\n{heading}\n{old_text}"
            )
        return (
            f"Error: update_section refused — this would cut '{section}' by {_pct}% "
            f"({_old_cmp} chars of prose now, {_new_cmp} in what you sent; links are "
            f"discounted). Folding in a new source should preserve what is already there.\n\n"
            f"If you can reproduce the section, resend it with your additions merged into "
            f"the existing text — that is the better result.\n\n"
            f"If you cannot — at {_old_cmp} chars this section is long, and re-emitting "
            f"it in full is where that fails — then do NOT keep retrying a shortened "
            f"version: call append_section(path, section, text) with only the new material. "
            f"That adds it without touching what is already there. Retrying this call with "
            f"another condensed rewrite will be refused again.\n\n"
            f"If you are deliberately reorganizing this page — moving this material to "
            f"another section rather than losing it — pass allow_shrink=true. Write it to "
            f"its new home FIRST and confirm that call succeeded, then shrink this one."
        )

    # The opposite failure to the one above, and the one nothing caught: a summary section
    # grown by one dated news sentence per ingest until it is a pile. See
    # _accreted_dated_sentences.
    _dated = _accreted_dated_sentences(section, old_text, new_text)
    if _dated:
        log.warning("update_section: refused %s '%s' — %d dated sentence(s) bolted onto a "
                    "summary section", path, section, len(_dated))
        _others = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))
                   if _norm_heading(n) != _norm_heading(section)]
        return _summary_accretion_refusal("update_section", path, section, _dated, _others)

    # The content is placed UNDER the existing heading, so a copy of that heading at the
    # top of it lands directly beneath the real one — "## Key Policies" twice, with the
    # resent section body under the second. Asking for "the section's full new text"
    # invites exactly this, and it is unambiguous what was meant, so drop it rather than
    # refuse. Only an exact match for this section's own heading; a genuine subheading
    # (deeper level, or different text) is left alone.
    new_text = re.sub(r"^\s*#{1,6}[ \t]*(\S.*?)[ \t]*\n+",
                      lambda m: "" if _norm_heading(m.group(1)) == _norm_heading(section) else m.group(0),
                      new_text, count=1)

    addition = _strip_broken_wiki_links(new_text, p)
    new_body = body[:start] + "\n\n" + addition + "\n\n" + body[end:].lstrip("\n")

    # Whatever is left must still not collide with the rest of the page — the content can
    # carry headings of its own, and one of those matching a section elsewhere would split
    # the page in two places that both claim the same name.
    #
    # Only duplicates this edit INTRODUCES. A page that already has them — and there are
    # plenty, made before the write paths refused them — must stay editable: update_section
    # rewrites one section's body and cannot merge a duplicate pair elsewhere on the page,
    # so refusing it for one is a deadlock with no move that succeeds. Blocking every edit
    # to a damaged page also blocks the edits that would improve it.
    _dupes = [d for d in _heading_dupes(new_body)
              if _norm_heading(d) not in {_norm_heading(x) for x in _heading_dupes(body)}]
    if _dupes:
        # Naming the constraint is not enough. This refusal used to end "Send the section's
        # body only" — which says what to delete and nothing about where the deleted
        # material should go, so an observed ingest spent two rounds resending the same
        # call and then complied by dropping the heading and leaving that section's text
        # inside Overview. The material was not junk; it was a second section's content,
        # written in the only call the model could see. Principle 4: name the move.
        _existing = {_norm_heading(n) for _lvl, n in _page_section_names(body, _fm_title(frontmatter))}
        _elsewhere = [d for d in _dupes if _norm_heading(d) in _existing]
        if _elsewhere:
            _named = ", ".join(repr(d) for d in _elsewhere)
            _one = _elsewhere[0]
            return (
                f"Error: update_section refused — {_named} "
                f"{'are already sections' if len(_elsewhere) > 1 else 'is already a section'} "
                f"of {path}, and this call writes {section!r}, so the page would end up "
                f"with two of them.\n\n"
                f"The text you wrote for {_one!r} is not wasted — it needs its own call. "
                f"update_section edits one section per call:\n"
                f"  update_section(path={path!r}, section={_one!r}, content=<that text>)\n"
                f"and append_section(path, section, text) adds to a section, or creates one "
                f"that does not exist yet.\n\n"
                f"Send only the body of {section!r} in this call — no headings."
            )
        return (
            f"Error: update_section refused — the content you sent repeats "
            f"{'these headings' if len(_dupes) > 1 else 'this heading'}: "
            f"{', '.join(repr(d) for d in _dupes)}. A heading can appear once on a page. "
            f"Merge what you wrote under each into a single block, or give the second one "
            f"a name of its own."
        )

    _title = _fm_title(frontmatter)
    new_body, _renamed, _collided = _absorb_date_qualifiers(new_body, body, _title)
    for _before, _after in _renamed:
        log.info("update_section: %s — dropped the date qualifier from '%s', now '%s'",
                 path, _before, _after)
    _bad = [b for b in _bad_headings(new_body, _title)
            if _norm_heading(b[0]) not in {_norm_heading(x[0])
                                           for x in _bad_headings(body, _title)}]
    if _bad:
        return _bad_heading_error("update_section", _bad, _title, _collided)

    new_content = frontmatter + new_body
    if not new_content.endswith("\n"):
        new_content += "\n"
    new_content = _set_fm_field(new_content, "updated", f"updated: {_dt.date.today().isoformat()}")
    if p.parent.name in ("entities", "concepts", "synthesis"):
        new_content = _merge_sources_field(new_content, p)
    new_content = normalize_timeline(new_content)
    new_content = _inject_sources_section(new_content, p)

    if wiki_rel not in _ctx()._session_entity_pages and wiki_rel not in _ctx()._session_updated_pages:
        _ctx()._session_updated_pages.append(wiki_rel)
    # The page on disk no longer matches whatever this session last read in full, so a
    # later whole-file update_file composed from that read would silently undo this edit.
    # Only update_file is affected: this tool re-reads the file every call and replaces a
    # single span, so it cannot lose anything outside the section it is rewriting.
    _ctx()._session_stale_pages.add(wiki_rel)
    _atomic_write(p, new_content)
    _autolink_now(p)
    # Prose lengths, and the size actually on disk. The old message compared the linked
    # text on the page against the plain text sent, then quoted a page size taken before
    # the autolink above had run — so a faithful rewrite looked like a steady shrink, and
    # the byte count was never what the file weighed.
    return (f"Rewrote '{section}' in {path} ({_old_cmp} -> {_unlinked_len(addition)} chars "
            f"of prose, page now {p.stat().st_size} bytes)")


def _append_section(args: dict) -> str:
    """Add text to one section of a page without rewriting the rest of it.

    update_file replaces the whole file, which means an ingest adding one paragraph must
    re-emit every character of the page. Past roughly 35-40K chars that stops working:
    the model either exceeds its output budget or — far more often, and the reason this
    tool exists — silently condenses the page to fit, which the shrink guard then refuses,
    leaving the ingest with no move that succeeds. Appending has none of those failure
    modes: nothing existing is reproduced, so nothing can be lost or truncated, and the
    cost does not grow with the page.

    Because it cannot destroy existing content, the read-before-write and read-coverage
    requirements that protect update_file do not apply here.
    """
    import datetime as _dt
    path    = args.get("path", "")
    section = (args.get("section") or "").strip()
    text    = (args.get("text") or "").strip()

    if not path or not section or not text:
        return ("Error: append_section requires 'path', 'section' and 'text', e.g. "
                '{"path": "wiki/entities/foo.md", "section": "Positions", '
                '"text": "- New claim from this source."}')

    p = REPO_ROOT / path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return f"Error: append_section only writes inside wiki/. Got: {path}"
    if not p.exists():
        return (f"Error: append_section refused — {path} does not exist."
                f"{_elsewhere_hint(p) or ' Use create_file for new pages.'}")
    for _reserved in ("log.md", "index.md"):
        if p.resolve() == (WIKI_DIR / _reserved).resolve():
            return f"Error: append_section refused on wiki/{_reserved} — it is managed automatically."
    try:
        p.resolve().relative_to((WIKI_DIR / "sources").resolve())
        return ("Error: append_section refused — wiki/sources/ pages are immutable. "
                "Add the information to the relevant entity or concept page instead.")
    except ValueError:
        pass
    if section.strip().lower() == "sources":
        return ("Error: append_section refused — the ## Sources section is generated from "
                "the sources: frontmatter. Append to a content section instead.")

    content = p.read_text(encoding="utf-8", errors="replace")
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_m.group(1), content[fm_m.end():]) if fm_m else ("", content)

    addition = _strip_broken_wiki_links(text, p)

    head_m = re.search(r"^(#{1,6})[ \t]*" + re.escape(section) + r"[ \t]*$", body, re.MULTILINE | re.IGNORECASE)
    if head_m is None:
        # Fall back to a normalized comparison before concluding the section is new. An
        # exact match misses "Key Policies" when asked for "Key Policies:", and the miss is
        # expensive: this tool then creates a second section, leaving the page with two
        # headings for one subject and the material split across them.
        _want = _norm_heading(section)
        for _m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
            if _norm_heading(_m.group(2)) == _want:
                head_m = _m
                log.info("append_section: '%s' matched existing heading '%s' in %s",
                         section, _m.group(2).strip(), path)
                break
    if head_m:
        level = len(head_m.group(1))
        # End of this section = the next heading at the same or a higher level.
        nxt = re.compile(r"^#{1," + str(level) + r"}[ \t]*\S", re.MULTILINE)
        nxt_m = nxt.search(body, head_m.end())
        at = nxt_m.start() if nxt_m else len(body)
        # Appending to a summary section is accretion BY CONSTRUCTION — this tool cannot
        # revise what is there — so the same check applies, through the same helper. Guard
        # one write path and the model simply reaches the section by the other.
        _existing_text = body[head_m.end():at]
        # `section` is the caller's spelling, and the fallback above matched on normalized
        # equality, so it is the right name to test — the two regexes do not even have the
        # same group count, which makes reading the heading back out of the match fragile.
        _dated = _accreted_dated_sentences(section, _existing_text,
                                           _existing_text + "\n\n" + addition)
        if _dated:
            log.warning("append_section: refused %s '%s' — %d dated sentence(s) bolted "
                        "onto a summary section", path, section, len(_dated))
            _others = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))
                       if _norm_heading(n) != _norm_heading(section)]
            return _summary_accretion_refusal("append_section", path, section,
                                              _dated, _others)
        # And the growth nothing bounded: a section that outgrows what any tool can rewrite
        # can only ever be appended to again. Checked AFTER the summary rule, which is the
        # more specific finding where both apply — the same precedence _bad_headings keeps,
        # and its refusal explains the rename this one cannot.
        _grown = _unlinked_len(_existing_text + "\n\n" + addition)
        if not _section_rewritable(_grown):
            log.warning("append_section: refused %s '%s' — %d chars would be past the "
                        "rewrite budget (%d)", path, section, _grown,
                        output_budget_chars() // 2)
            return _section_ratchet_refusal(path, section, _unlinked_len(_existing_text),
                                            body, _fm_title(frontmatter))
        new_body = body[:at].rstrip() + "\n\n" + addition + "\n\n" + body[at:].lstrip("\n")
        where = f"appended to '{section}'"
        _created_note = ""
        _is_new_section = False
    else:
        # New section — place it before ## Sources, which is always rendered last.
        src_m = re.search(r"^#{1,6}[ \t]*Sources[ \t]*$", body, re.MULTILINE | re.IGNORECASE)
        at = src_m.start() if src_m else len(body)
        new_body = (body[:at].rstrip() + f"\n\n## {section}\n\n" + addition + "\n\n"
                    + body[at:].lstrip("\n"))
        where = f"created section '{section}'"
        # A new section on a page that already had some is the other half of the template
        # problem. The model reaches here assuming LOBOTOMY.md's headings — "Positions" —
        # on a page that has grown its own — "Political Stances" — and a second section
        # for the same thing appears with nothing to notice it: _heading_dupes cannot see
        # it, because the NAMES differ.
        #
        # Reported, not refused. Creating a section is legitimate and sometimes exactly
        # right, and a refusal here would have no escape hatch — there is no "yes, really"
        # argument, so the model would either loop or give up, which is principle 4. So
        # the write succeeds and the reply names what else is on the page, which is the
        # one thing the model did not have.
        _existing = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))]
        # How MANY this session has already created here, which is the defect the
        # dated-heading rule was a proxy for and could not see.
        _budget_refusal, _budget_note = _new_section_budget(path, section, _existing)
        if _budget_refusal:
            log.warning("append_section: refused %s '%s' — section budget spent", path, section)
            return _budget_refusal
        if _existing:
            log.info("append_section: %s — created '%s' alongside %s",
                     path, section, ", ".join(_existing))
            _created_note = (
                f"\n\nNOTE: this page already had these sections: {', '.join(_existing)}. "
                f"A new heading was added because none of them is named {section!r}. If one "
                f"of them already covers this material, that is a duplicate — move the text "
                f"with update_section and leave {section!r} empty."
            )
        else:
            _created_note = ""
        _created_note += _budget_note
        _is_new_section = True

    _title = _fm_title(frontmatter)
    new_body, _renamed, _collided = _absorb_date_qualifiers(new_body, body, _title)
    for _before, _after in _renamed:
        log.info("append_section: %s — dropped the date qualifier from '%s', now '%s'",
                 path, _before, _after)
    _bad = [b for b in _bad_headings(new_body, _title)
            if _norm_heading(b[0]) not in {_norm_heading(x[0])
                                           for x in _bad_headings(body, _title)}]
    if _bad:
        return _bad_heading_error("append_section", _bad, _title, _collided)

    new_content = frontmatter + new_body
    if not new_content.endswith("\n"):
        new_content += "\n"
    new_content = _set_fm_field(new_content, "updated", f"updated: {_dt.date.today().isoformat()}")
    if p.parent.name in ("entities", "concepts", "synthesis"):
        new_content = _merge_sources_field(new_content, p)
    new_content = normalize_timeline(new_content)
    new_content = _inject_sources_section(new_content, p)

    wiki_rel = str(p.relative_to(WIKI_DIR))
    if wiki_rel not in _ctx()._session_entity_pages and wiki_rel not in _ctx()._session_updated_pages:
        _ctx()._session_updated_pages.append(wiki_rel)
    # The page on disk no longer matches whatever this session last read in full, so a
    # later whole-file update_file composed from that read would silently undo this edit.
    # Only update_file is affected: this tool re-reads the file every call and replaces a
    # single span, so it cannot lose anything outside the section it is rewriting.
    _ctx()._session_stale_pages.add(wiki_rel)
    _atomic_write(p, new_content)
    _autolink_now(p)
    # Counted only once the write has actually landed. Counting at the check would spend
    # the budget on a call the heading rules went on to refuse, so a model correcting a
    # heading name would find the budget gone for a section it never created.
    if _is_new_section:
        try:
            _seen = _ctx()._session_new_sections
            _seen[path] = _seen.get(path, 0) + 1
        except Exception:
            pass
    return (f"{where} in {path} (+{len(addition)} chars, page now {len(new_content)} bytes)"
            + _created_note)


_TIMELINE_HEADING = "Timeline"
# A timeline bullet: "- **2026-03-14** — the Pennsylvania Department of Health confirms…"
# The em dash separator is what the writer produces; the parser accepts a hyphen too,
# because that is what a model reaching for the format from memory tends to type.
# Recognising a timeline bullet and writing one are deliberately different jobs. Writing
# has exactly one shape; reading accepts every shape a hand-written timeline comes in —
# bold date or bare, em dash, en dash, hyphen or colon. A bullet this does not match is
# filed as prose and kept, which is why it must be generous: an unrecognised entry did not
# merely go unsorted, it went undeduplicated, and the same fact was written again beneath
# it. The date is matched greedily so the hyphens inside 2026-09-12 cannot be read as the
# separator, and a bullet with a date and no text stays prose.
#
# **A span is one of those shapes.** Observed on a page with a single source, where the
# model wrote `- 2026-10-01 to 2026-10-02: Darya Shipilova dies…` in `create_file`'s body:
# no shape here matched it, so it was filed as prose and kept ABOVE the bullets — out of
# order, with a blank line after it, and exempt from deduplication. A source that is unsure
# which of two days an event fell on says so, so this is not an exotic input.
#
# The span is preserved rather than flattened to its first day: "died on the 1st" and "died
# on the 1st or 2nd" are different claims, and dropping the second date would be the tool
# inventing precision the source declined to give. Sorting uses the START
# (`_tl_start`), which is where a span belongs relative to the days it covers.
#
# A plain hyphen is allowed as the range separator even though it is also a text separator,
# because the two cannot collide: the range alternative only matches when a DATE follows the
# hyphen AND a separator follows that date, so `- **2026-09-25** - A technician…` takes the
# hyphen as its separator (no date after it) and `- 1999 - 2001 saw a decline` stays prose
# (no separator after 2001) exactly as before.
_TL_RANGE = r"(?:[ \t]*(?:to|through|until|–|—|-)[ \t]*(\d{4}(?:-\d{2}){0,2})(?![-\d]))?"
_TL_BULLET_RE = re.compile(
    r"^[-*][ \t]*(?:\*\*|__)?[ \t]*(\d{4}(?:-\d{2}){0,2})(?![-\d])" + _TL_RANGE +
    r"[ \t]*(?:\*\*|__)?[ \t]*"
    r"[:—–-][ \t]*(\S.*)$")
_TL_DATE_RE = re.compile(r"^\d{4}(?:-\d{2}){0,2}$")
# A date as it is stored and displayed: one date, or a span. `add_timeline_entry` accepts
# both, because the normalizer above blesses both — a tool that refused what every write
# path then wrote onto the page would leave no way to edit it (principle 4).
_TL_SPAN_RE = re.compile(r"^(\d{4}(?:-\d{2}){0,2}) to (\d{4}(?:-\d{2}){0,2})$")


def _tl_date_text(start: str, end: "str | None") -> str:
    """The canonical stored form of a bullet's date. One shape for a span, as there is one
    shape for a single date — `to` whichever of to/through/until/–/— was written."""
    return f"{start} to {end}" if end and end != start else start


def _tl_start(date: str) -> str:
    """The first date of a stored date, span or not. Sorting, the future check and the
    duplicate check all key on this, so a span cannot sort or validate by its tail."""
    m = _TL_SPAN_RE.match(date)
    return m.group(1) if m else date

# Words that carry no fact. Only used to compare two entries for the same date, never to
# alter what is stored.
_TL_STOP = frozenset(
    "a an the of to in on at for from by with and or as is are was were be been being "
    "that this these those it its their his her they he she s".split())


def _tl_sort_key(date: str) -> str:
    """Pad a partial date so lexical order is chronological. '2026' -> '2026-00-00',
    '2026-03' -> '2026-03-00', so a month-only entry sorts before any day in that month
    and a year-only entry before any month in that year — which is where a vaguer date
    belongs relative to the precise ones it contains."""
    parts = _tl_start(date).split("-")
    while len(parts) < 3:
        parts.append("00")
    return "-".join(parts)


def _render_timeline(entries: "list[tuple]") -> str:
    """Entries as (date, text, seq) -> the section body, chronological.

    seq is the entry's existing position and breaks ties, so two events sharing a date
    keep the order they were written in and re-rendering an unchanged section is a no-op.
    """
    return "\n".join(f"- **{d}** — {t}" for d, t, _ in
                      sorted(entries, key=lambda e: (_tl_sort_key(e[0]), e[2])))


def _parse_timeline(section_text: str):
    """A Timeline section's text -> (prose lines, entries as (date, text, seq)).

    Anything that is not a dated bullet — an introductory sentence, a stray note — is
    prose, kept above the bullets in the order found. The tool has no business discarding
    text it did not write.
    """
    entries, prose = [], []
    for line in section_text.split("\n"):
        m = _TL_BULLET_RE.match(line.strip())
        if m:
            entries.append((_tl_date_text(m.group(1), m.group(2)),
                            m.group(3).strip(), len(entries)))
        elif line.strip():
            prose.append(line.rstrip())
    return prose, entries


def _tl_tokens(text: str) -> frozenset:
    """The meaningful words of an entry, with links flattened to their text — the
    autolinker will have rewritten whatever is already on the page."""
    t = _MD_LINK_RE.sub(r"\1", text).lower()
    return frozenset(w for w in re.sub(r"[^a-z0-9]+", " ", t).split()
                     if w and w not in _TL_STOP)


def _tl_dedupe(entries: "list[tuple]") -> "list[tuple]":
    """Drop entries that say nothing the page does not already say on the same date.

    Two sources reporting one event word it differently, and a page whose timeline was
    written by hand before add_timeline_entry ever saw it states the same facts again in
    the tool's own format. Comparing exact text catches neither, which is how one page
    ended up carrying a death on 2026-09-12 three times over.

    The rule is deliberately narrow: same date, and every meaningful word of one entry
    already present in the other. That entry adds no fact, so the longer one is kept — it
    is the one carrying the extra detail — in the shorter one's position, since position
    is what keeps rendering stable. Two entries that each contribute a word the other
    lacks are two events on one day, and both stay.
    """
    kept: list = []
    for d, t, seq in entries:
        tk = _tl_tokens(t)
        for i, (kd, kt, kseq) in enumerate(kept):
            if kd != d:
                continue
            ktk = _tl_tokens(kt)
            if tk and tk <= ktk:
                break
            if ktk and ktk <= tk:
                kept[i] = (d, t, kseq)
                break
        else:
            kept.append((d, t, seq))
    return kept


_LOOKUP_LIST_SECTIONS = ("entities", "concepts")


def sort_lookup_lists(content: str) -> str:
    """Alphabetize the bullet rows under a source page's `## Entities` / `## Concepts`.

    These two are lookup tables — CLAUDE.md calls them that, and `_is_lookup_row` gives
    them their own autolinking rule for the same reason: a reader arrives at a row out of
    order, looking for a name. An unordered lookup table makes them scan the whole thing,
    and these run to dozens of rows.

    Deliberately NOT applied to `## Claims`, which is prose in bullet form and reads top to
    bottom, nor to `## Timeline`, which is chronological and belongs to
    `normalize_timeline`. Sorting either would destroy meaning rather than impose order.

    The sort key is the row's text with link syntax flattened and case folded: on disk
    these rows are already autolinked, so sorting raw text would order by `[` and then by
    target path. Only a contiguous run of bullets directly under the heading is touched, so
    a paragraph introducing the list stays where it is.

    Idempotent by construction — sorting a sorted list is a no-op — which matters because
    `heal_pages` runs at startup and after every ingest, and a normalizer that rewrote on
    every pass would fill page history with empty revisions forever.

    **Stated gap: bullets only, where `lookup_list_rows` reads every shape.** That reader
    was shared out to the lowercase check and `_listed_names` because all three were blind
    to a numbered or unmarked list in the same way; this one is deliberately left behind,
    because reordering the others is not the same operation. Sorting `1.` rows moves the
    numbers with them and has to renumber, and a table has a header and a separator row that
    must stay at the top — both are real work with their own failure modes, against a list
    that is merely unsorted. `LOBOTOMY.md` asks for a `- ` bullet list for this reason.
    """
    lines = content.splitlines(keepends=True)
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^##[ \t]+(\S.*?)[ \t]*$", line.rstrip("\n"))
        out.append(line)
        i += 1
        if not m or _norm_heading(m.group(1)) not in _LOOKUP_LIST_SECTIONS:
            continue
        while i < len(lines) and not re.match(r"^[-*+][ \t]", lines[i]):
            if re.match(r"^#{1,6}[ \t]", lines[i]):
                break
            out.append(lines[i])
            i += 1
        start = i
        while i < len(lines) and re.match(r"^[-*+][ \t]", lines[i]):
            i += 1
        rows = lines[start:i]
        if len(rows) > 1:
            def _key(r):
                t = re.sub(r"^[-*+][ \t]+", "", r.rstrip("\n"))
                return _MD_LINK_RE.sub(r"\1", t).strip().casefold()
            had_final_newline = rows[-1].endswith("\n")
            rows = sorted(rows, key=_key)
            rows = [r if r.endswith("\n") else r + "\n" for r in rows]
            if not had_final_newline:
                rows[-1] = rows[-1].rstrip("\n")
        out.extend(rows)
    return "".join(out)


def normalize_timeline(content: str) -> str:
    """Canonicalize a page's ## Timeline: one format, chronological, no restatements.

    `add_timeline_entry` owns the Timeline, and LOBOTOMY.md says so — but `create_file`
    writes a whole page in one call, so a page about an unfolding event is born with a
    hand-written timeline before the tool has anything to add to. Those bullets came in a
    different shape, the tool did not recognise them, filed them as prose, kept them above
    its own list, and then wrote every one of the same facts a second time underneath.

    A rule the model has no way to obey at create_file time is not worth a refusal, so the
    hand-written form is absorbed here instead, on every write path. Returns the content
    unchanged when there is no Timeline or nothing to fix, so it is safe to call always.
    """
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_m.group(1), content[fm_m.end():]) if fm_m else ("", content)
    found = _find_section(body, _TIMELINE_HEADING)
    if not found:
        return content
    _head, start, end = found
    prose, entries = _parse_timeline(body[start:end])
    if not entries:
        return content
    rendered = _render_timeline(_tl_dedupe(entries))
    tail = body[end:].lstrip("\n")
    section = ("\n\n" + ("\n".join(prose) + "\n\n" if prose else "") + rendered
               + ("\n\n" if tail else "\n"))
    new_body = body[:start] + section + tail
    return frontmatter + new_body if new_body != body else content


def _add_timeline_entry(args: dict) -> str:
    """Add one dated entry to a page's ## Timeline, in chronological position.

    An unfolding story — an outbreak, an election, a trial — arrives as a series of
    sources over days or weeks, and the wiki has no way to accumulate it: the material
    becomes a dated section that nothing ever revisits, or it scatters across whichever
    standing pages each day's story happened to mention. A Timeline is where that
    material belongs, and this is the tool that maintains it.

    Insertion is sorted, not appended, because sources are not ingested in the order the
    events happened — a background piece read today may describe something from last
    month. Asking the model to find the right insertion point by hand is the kind of
    instruction this project has repeatedly found does not hold; sorting here costs
    nothing and cannot be got wrong.

    The whole section is re-sorted on every insert, so a timeline that is already out of
    order — written before this tool existed, or edited by hand — heals the first time
    anything is added to it.
    """
    import datetime as _dt
    path = args.get("path", "")
    date = (args.get("date") or "").strip()
    text = (args.get("text") or "").strip()

    if not path or not date or not text:
        return ("Error: add_timeline_entry requires 'path', 'date' and 'text', e.g. "
                '{"path": "wiki/entities/pennsylvania-measles-outbreak.md", '
                '"date": "2026-03-14", "text": "State health officials confirm 12 cases '
                'in Lancaster County."}')

    # A span is accepted, because `normalize_timeline` stores one and this tool has to be
    # able to write what the page already holds. Normalized to the one stored shape first,
    # so "2026-10-01 - 2026-10-02" and "2026-10-01 through 2026-10-02" cannot both sit on
    # one page as different-looking dates for one event.
    _span = _TL_BULLET_RE.match("- " + date + ": x")
    if _span and _span.group(2):
        date = _tl_date_text(_span.group(1), _span.group(2))
    if not (_TL_DATE_RE.match(date) or _TL_SPAN_RE.match(date)):
        return (f"Error: add_timeline_entry refused — date {date!r} is not a date. Use "
                f"YYYY-MM-DD, or YYYY-MM / YYYY when the source is vaguer than that "
                f"(a story saying 'in March' gives you 2026-03, not a guessed day), or "
                f"'YYYY-MM-DD to YYYY-MM-DD' when the source itself gives a span and will "
                f"not say which day. "
                f"A date you cannot pin down at all does not belong on a timeline — put "
                f"it in the prose of the section it concerns.")
    # The END of a span is the part that can be in the future, so both ends are checked.
    for _d in {_tl_start(date), date.split(" to ")[-1]}:
        if _d > _dt.date.today().isoformat():
            return (f"Error: add_timeline_entry refused — {_d} is in the future. A timeline "
                    f"records what has happened; a scheduled event belongs in the prose of "
                    f"the relevant section until it does.")

    text = " ".join(text.split())
    text = re.sub(r"^[-*][ \t]*", "", text)
    # A model handed a "- **date** — text" format tends to send the whole bullet as the
    # text. Take the text half rather than refusing, and never render the date twice.
    # Only when the echoed date is the one we were handed. The bullet parser is loose on
    # purpose, and an entry that legitimately opens with a year and a dash — "1999 - 2001
    # saw a decline" — must not be silently beheaded.
    _echo = _TL_BULLET_RE.match("- " + text)
    if _echo and _tl_date_text(_echo.group(1), _echo.group(2)) == date:
        text = _echo.group(3).strip()
    if not text:
        return "Error: add_timeline_entry refused — the entry has no text, only a date."
    if text.lstrip().startswith("#"):
        return ("Error: add_timeline_entry refused — a timeline entry is one sentence of "
                "prose, not a heading.")

    p = REPO_ROOT / path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return f"Error: add_timeline_entry only writes inside wiki/. Got: {path}"
    if not p.exists():
        return (f"Error: add_timeline_entry refused — {path} does not exist."
                f"{_elsewhere_hint(p) or ' Use create_file for new pages.'}")
    for _reserved in ("log.md", "index.md"):
        if p.resolve() == (WIKI_DIR / _reserved).resolve():
            return f"Error: add_timeline_entry refused on wiki/{_reserved} — it is managed automatically."
    try:
        p.resolve().relative_to((WIKI_DIR / "sources").resolve())
        return ("Error: add_timeline_entry refused — wiki/sources/ pages are immutable. "
                "The timeline belongs on the entity page for the event itself.")
    except ValueError:
        pass

    content = p.read_text(encoding="utf-8", errors="replace")
    fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_m.group(1), content[fm_m.end():]) if fm_m else ("", content)

    head_m = None
    for m in re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE):
        if _norm_heading(m.group(2)) == _norm_heading(_TIMELINE_HEADING):
            head_m = m
            break

    if head_m:
        level = len(head_m.group(1))
        nxt = re.search(r"^#{1," + str(level) + r"}[ \t]*\S", body[head_m.end():], re.MULTILINE)
        sec_start = head_m.end()
        sec_end = sec_start + nxt.start() if nxt else len(body)
        section_text = body[sec_start:sec_end]
    else:
        section_text = ""

    prose, entries = _parse_timeline(section_text)

    # Re-ingesting the same story, or two sources reporting one event, must not double
    # the entry. _tl_dedupe decides, so the tool and the whole-page normalizer cannot
    # disagree about what counts as a restatement: if the new entry survives alongside
    # the existing ones it is a new fact, and if it does not it was already there.
    _kept = _tl_dedupe(entries)
    _merged = _tl_dedupe(_kept + [(date, text, len(_kept))])
    # Counting entries is not enough: a fuller wording REPLACES the restatement it
    # absorbs, so the list is the same length and the page still changed. Compare what
    # the section will say.
    if [(d, t) for d, t, _ in _merged] == [(d, t) for d, t, _ in _kept]:
        return (f"Timeline entry for {date} is already on {path} — nothing to add. "
                f"If this source adds detail to it, use update_section or "
                f"replace_text to revise that entry rather than repeating it.")
    entries = _merged

    rendered = _render_timeline(entries)
    new_section = "\n\n" + ("\n".join(prose) + "\n\n" if prose else "") + rendered + "\n\n"

    if head_m:
        new_body = body[:sec_start] + new_section + body[sec_end:].lstrip("\n")
        where = f"added to '{_TIMELINE_HEADING}'"
    else:
        # A new Timeline goes before ## Sources, which is always rendered last.
        src_m = re.search(r"^#{1,6}[ \t]*Sources[ \t]*$", body, re.MULTILINE | re.IGNORECASE)
        at = src_m.start() if src_m else len(body)
        new_body = (body[:at].rstrip() + f"\n\n## {_TIMELINE_HEADING}" + new_section
                    + body[at:].lstrip("\n"))
        where = f"created '{_TIMELINE_HEADING}'"

    new_content = frontmatter + new_body
    if not new_content.endswith("\n"):
        new_content += "\n"
    new_content = _set_fm_field(new_content, "updated", f"updated: {_dt.date.today().isoformat()}")
    if p.parent.name in ("entities", "concepts", "synthesis"):
        new_content = _merge_sources_field(new_content, p)
    new_content = normalize_timeline(new_content)
    new_content = _inject_sources_section(new_content, p)

    wiki_rel = str(p.relative_to(WIKI_DIR))
    if wiki_rel not in _ctx()._session_entity_pages and wiki_rel not in _ctx()._session_updated_pages:
        _ctx()._session_updated_pages.append(wiki_rel)
    _ctx()._session_stale_pages.add(wiki_rel)
    _atomic_write(p, new_content)
    _autolink_now(p)

    # The new entry is not necessarily last: if it absorbed a shorter restatement it took
    # that one's position. Locate it by what it says, not by where it was appended.
    _new_i = max(i for i, e in enumerate(entries) if (e[0], e[1]) == (date, text))
    _pos = sorted(range(len(entries)),
                  key=lambda i: (_tl_sort_key(entries[i][0]), entries[i][2])).index(_new_i)
    return (f"{where} in {path}: {date} placed at position {_pos + 1} of {len(entries)} "
            f"(page now {len(new_content)} bytes)")


def _list_dir(directory: str) -> str:
    d = REPO_ROOT / directory
    if not d.is_dir():
        return f"Error: not a directory: {directory}"
    entries = sorted(d.iterdir())
    if not entries:
        return "(empty)"
    return "\n".join(
        f"  [{'dir' if e.is_dir() else 'file'}]  {e.relative_to(REPO_ROOT)}"
        for e in entries
    )


_fetch_cache: dict[str, str] = {}
_fetch_cache_lock = threading.Lock()

# Cache for the autolinker title map.  Stores (title, wiki-relative-path) pairs
# built by scanning all wiki page frontmatter.  Invalidated whenever any wiki
# page is written so it is rebuilt at most once per batch of autolink calls.
_title_map_cache: list[tuple[str, str]] | None = None  # (title, wiki_rel_path)
_title_regex_cache: dict = {}  # title -> compiled regex; cleared whenever the map rebuilds
_title_tokens_cache: dict = {}  # title -> frozenset of \w+ tokens it needs; cleared with the above
# Titles (lowercased) whose pages carry no_autolink. They stay IN the title map, because
# lookup_titles and done()'s completeness check both resolve names through it and must
# still know the page exists — dropping them was how a page could be reported missing and
# duplicated. Only _autolink consults this set, and only to decline to link them.
_no_autolink_titles: set = set()
_title_map_built_at: float = 0.0  # time.time() when the cache was last (re)built
# Files this process wrote through _atomic_write's vetting since the last rebuild, mapped
# to the exact post-write mtime that was vetted. The staleness backstop exempts a file
# only when its current mtime equals its vetted mtime — any later touch (including a
# bypass write from another process) mismatches and is still caught.
_vetted_mtimes: dict = {}

# ---------------------------------------------------------------------------
# Thread-local per-job session state — replaces the old module-level globals.
# Each worker thread gets its own isolated copy; Flask request threads never
# share state with the background worker.
# ---------------------------------------------------------------------------
_tl = threading.local()


def _ctx():
    """Return thread-local session context, initializing if needed."""
    t = _tl
    if not hasattr(t, '_current_inbox_path'):
        t._current_inbox_path = ""
        t._current_inbox_url = ""
        t._current_source_page = ""
        t._session_entity_pages = []
        t._session_updated_pages = []
        t._session_read_pages = set()
        t._session_read_coverage = {}
        t._session_read_sections = set()
        t._session_tool_calls = []
        t._session_search_counts = {}
        t._done_refusals = 0
        t._done_progress_mark = None
        t._session_incomplete = []
        t._session_snapshotted = set()
        t._session_stale_pages = set()
        t._session_progress_last = None
        t._routes_given = {}
        t._summary_refusals = {}
        t._session_new_sections = {}
    return t


def init_session(inbox_path: str = "", inbox_url: str = "") -> None:
    """Reset per-job session state on the current thread. Call this in the worker thread before each job."""
    t = _tl
    t._current_inbox_path = inbox_path
    t._current_inbox_url = inbox_url
    # A reason left over from the previous job would mislabel this one's history.
    t._write_reason = "ingest" if inbox_path else ""
    t._current_source_page = ""
    t._session_entity_pages = []
    t._session_updated_pages = []
    t._session_read_pages = set()
    t._session_read_coverage = {}
    t._session_read_sections = set()
    t._session_tool_calls = []
    t._session_search_counts = {}
    t._done_refusals = 0
    t._done_progress_mark = None
    t._session_incomplete = []
    t._session_snapshotted = set()
    t._session_stale_pages = set()
    t._session_progress_last = None
    t._routes_given = {}
    t._summary_refusals = {}
    #: Sections this session has CREATED on each existing page — the measurable form of
    #: "a heading per headline". See `_new_section_budget`.
    t._session_new_sections = {}


def _backfill_inbox_from_fetch(url: str, content: str) -> None:
    """If a raw file is just a URL stub pointing to `url`, replace its body with fetched content."""
    import json as _json
    inbox = RAW_DIR
    if not inbox.is_dir():
        return
    for f in inbox.iterdir():
        if not f.is_file() or f.name == "index.md" or f.name.startswith("."):
            continue
        try:
            raw = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Parse frontmatter and body
        meta = {}
        body = raw
        if raw.startswith("---"):
            lines = raw.split("\n")
            end = next((i for i, l in enumerate(lines[1:], 1) if l.rstrip() == "---"), -1)
            if end != -1:
                for line in lines[1:end]:
                    if ":" in line:
                        k, _, v = line.partition(":")
                        meta[k.strip()] = v.strip().strip('"')
                body = "\n".join(lines[end + 1:]).strip()
        # Match: frontmatter url field OR body is just the URL
        file_url = meta.get("url", "").strip()
        body_is_stub = body.strip() in ("", url)
        if file_url != url and not body_is_stub:
            continue
        # Only backfill if there's no substantial body yet
        if len(body.strip()) > len(url) + 20:
            continue
        # Rebuild with content as body
        if meta:
            fm_lines = ["---"]
            for k, v in meta.items():
                fm_lines.append(f"{k}: {_json.dumps(v) if (chr(34) in v or ':' in v) else v}")
            fm_lines.append("---")
            new_text = "\n".join(fm_lines) + "\n\n" + content
        else:
            new_text = content
        _atomic_write(f, new_text)
        log.debug("Backfilled fetched content into %s", f.name)
        return


def _fetch_url(url: str) -> str:
    with _fetch_cache_lock:
        if url in _fetch_cache:
            log.debug("fetch_url cache hit: %s", url)
            return _fetch_cache[url]
    import urllib.parse
    from html.parser import HTMLParser
    from http.cookiejar import CookieJar

    class _Stripper(HTMLParser):
        _SKIP = {"script", "style", "noscript", "template"}
        def __init__(self):
            super().__init__()
            self._depth = 0
            self.chunks = []
        def handle_starttag(self, tag, attrs):
            if tag in self._SKIP: self._depth += 1
        def handle_endtag(self, tag):
            if tag in self._SKIP and self._depth: self._depth -= 1
        def handle_data(self, data):
            if not self._depth: self.chunks.append(data)

    headers = {
        "User-Agent":      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0.0.0 Safari/537.36",
        "Accept":          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "DNT":             "1",
    }

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    try:
        req  = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=15) as resp:
            ct  = resp.headers.get("Content-Type", "")
            raw = resp.read(2_000_000)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return (
                f"Error 403 Forbidden — {url}\n"
                "The site is blocking automated access. "
                "Save the article as a .txt/.html file and drop it in raw/ instead."
            )
        if e.code == 429:
            return f"Error 429 Too Many Requests — {url}\nRate limited. Try again later."
        return f"HTTP {e.code} fetching {url}: {e.reason}"
    except urllib.error.URLError as e:
        reason = str(e.reason) if hasattr(e, "reason") else str(e)
        if "timed out" in reason.lower() or "timeout" in reason.lower():
            msg = (
                f"Error: fetch timed out for {url}\n"
                "Do NOT retry fetch_url — the site is unreachable or too slow. "
                "Stop and ask the user to paste the article text instead."
            )
        else:
            msg = f"Error fetching {url}: {e}"
        with _fetch_cache_lock:
            _fetch_cache[url] = msg
        return msg
    except Exception as e:
        msg = f"Error: {e}"
        with _fetch_cache_lock:
            _fetch_cache[url] = msg
        return msg

    if "html" in ct.lower():
        import re as _re
        p = _Stripper()
        try:
            p.feed(raw.decode("utf-8", errors="replace"))
        except Exception as e:
            log.debug("HTML parse warning for %s: %s", url, e)
        text = _re.sub(r"\s+", " ", "".join(p.chunks)).strip()
        if not text:
            msg = (
                f"Fetched {url} but extracted no text.\n"
                "The page may require JavaScript to render (e.g. a SPA or Cloudflare-protected site).\n"
                "Save the article manually and drop it in raw/ instead."
            )
            with _fetch_cache_lock:
                _fetch_cache[url] = msg
            return msg
    else:
        text = raw.decode("utf-8", errors="replace")
    text = text[:50_000]
    with _fetch_cache_lock:
        _fetch_cache[url] = text
    _backfill_inbox_from_fetch(url, text)
    return text



def _linkify_log_paths(entry: str) -> str:
    """Replace bare wiki-relative .md paths in a log entry with titled markdown links.
    Paths are resolved relative to wiki/ (where log.md lives). Already-linked paths
    (inside [...](…)) are left alone."""
    import re
    combined = re.compile(
        r"(\[[^\]]*\]\([^)]*\))"           # group 1: existing link — skip
        r"|(?<!\()([^\s,\[]+\.md)\b"       # group 2: bare .md path
    )
    def _repl(m):
        if m.group(1):
            return m.group(1)
        raw_path = m.group(2)
        candidate = WIKI_DIR / raw_path
        if not candidate.exists():
            return m.group(2)
        text = candidate.read_text(encoding="utf-8", errors="replace")
        fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        title = None
        if fm:
            for line in fm.group(1).splitlines():
                if line.startswith("title:"):
                    title = line.split(":", 1)[1].strip().strip('"')
                    break
        if not title:
            return m.group(2)
        return f"[{title}]({raw_path})"
    return combined.sub(_repl, entry)


def _prepend_log(entry: str) -> str:
    """Prepend a log entry to wiki/log.md, preserving all existing entries."""
    log_path = WIKI_DIR / "log.md"
    if not log_path.exists():
        return "Error: wiki/log.md does not exist"
    entry = _linkify_log_paths(entry)
    text = log_path.read_text(encoding="utf-8")

    # Structure: frontmatter (---...---), prose paragraph, --- divider, then entries.
    # Find the end of the frontmatter block (the closing ***).
    fm_open = text.find("---")
    fm_close = text.find("\n---", fm_open + 3)
    if fm_close == -1:
        _atomic_write(log_path, text.rstrip() + "\n\n" + entry.strip() + "\n")
        return "Log entry prepended to wiki/log.md (no frontmatter close found)"

    # Find the --- divider that separates the prose intro from the entries.
    # fm_close points at the \n before the closing ---, so fm_close+4 skips past it.
    divider = text.find("\n---\n", fm_close + 4)
    if divider == -1:
        # No prose divider — insert right after the frontmatter close.
        insert_at = fm_close + 4  # character after the closing ---\n
        before = text[:insert_at]
        after  = text[insert_at:]
        _atomic_write(log_path, before + "\n" + entry.strip() + "\n\n" + after.lstrip("\n"))
        return "Log entry prepended to wiki/log.md (inserted after frontmatter)"

    # Insert new entry immediately after the divider.
    before = text[:divider + 5]   # up to and including \n---\n
    after  = text[divider + 5:]   # existing entries
    _atomic_write(log_path, before + "\n" + entry.strip() + "\n\n" + after.lstrip("\n"))
    return "Log entry prepended to wiki/log.md"


_DONE_SENTINEL = "__AGENT_DONE__:"

# Tools that put a page on disk. After one of these lands, the ingest is measurably
# further along, which is the only moment worth recounting.
def tool_arg_preview(fn_name: str, args: dict, limit: int = 80) -> str:
    """The one-line label for a tool call, wherever a progress view shows one.

    THREE places built this and one of them was wrong. The live `/chat/events` stream and
    the debug log both appended `§ <section>`; `serve.py`'s saved display log took
    `args["path"]` and nothing else — so while an ingest was running the chat page showed

        update_section wiki/entities/alberta.md § Overview

    and the moment it finished, the same turn redrew from history as

        update_section wiki/entities/alberta.md

    Thirty lines of `update_section` against the same handful of pages, with no way to tell
    which section any of them touched. The live view was never the problem; the record of
    it was.

    Section goes after `§` and a timeline date after `@` because dict order varies between
    calls — a preview that just took the first value showed the path on some calls and the
    section on others.
    """
    args = args or {}
    if fn_name == "add_timeline_entry":
        out = f'{args.get("path", "?")} @ {args.get("date", "?")}'
    elif fn_name in ("read_section", "update_section", "append_section"):
        out = f'{args.get("path", "?")} § {args.get("section", "?")}'
    elif fn_name in ("create_file", "update_file", "read_file"):
        out = str(args.get("path", next(iter(args.values()), "")))
    elif fn_name == "search_wiki":
        out = str(args.get("query", ""))
    elif fn_name == "fetch_url":
        out = str(args.get("url", ""))
    elif fn_name == "prepend_log":
        out = str(args.get("entry", ""))
    elif fn_name == "done":
        out = str(args.get("summary", ""))
    else:
        out = str(next(iter(args.values()), ""))
    return out[:limit]



_PAGE_WRITE_TOOLS = {"create_file", "update_file", "update_section",
                     "append_section", "replace_text", "add_timeline_entry"}

# Matches quoted wiki paths like 'sources/foo.md' or 'wiki/entities/bar.md'
_WIKI_PATH_RE = re.compile(r"'((?:wiki/)?(?:[\w-]+/)+[\w-]+\.md)'")


def _linkify_summary(text: str) -> str:
    """Turn quoted wiki paths in a done-summary into markdown links."""
    def _replace(m: re.Match) -> str:
        raw = m.group(1).removeprefix("wiki/")   # e.g. sources/foo.md
        url = "/wiki/" + raw.removesuffix(".md")  # e.g. /wiki/sources/foo
        return f"[{raw}]({url})"
    return _WIKI_PATH_RE.sub(_replace, text)


def _failure_reason(result, ok: bool) -> str:
    """One-line why, for the log's tool-call list. Empty for calls that succeeded."""
    if ok or not isinstance(result, str):
        return ""
    # The refusals lead with "Error: <tool> refused — <reason>"; keep the reason, drop the
    # boilerplate and the recovery instructions and any content handed back after them.
    text = result.split("\n", 1)[0]
    text = re.sub(r"^Error:\s*", "", text)
    text = re.sub(r"^\w+ refused\s*[—-]\s*", "", text)
    return text[:160].strip()


def _auto_write_log_entry() -> None:
    """Write a log entry automatically when done() fires and files were touched."""
    import datetime, re as _re
    today = datetime.date.today().isoformat()

    # Determine operation type
    operation = "ingest" if _ctx()._current_inbox_path else "edit"

    # Read article title from the source page frontmatter.
    title = ""
    if _ctx()._current_source_page:
        src_p = WIKI_DIR / _ctx()._current_source_page
        if src_p.exists():
            text = src_p.read_text(encoding="utf-8", errors="replace")
            title = _fm_title(text) or title
    if not title:
        title = "unknown"

    def _tag(wiki_rel: str) -> str:
        subdir = wiki_rel.split("/")[0] if "/" in wiki_rel else ""
        p = WIKI_DIR / wiki_rel
        name = wiki_rel.rsplit("/", 1)[-1].removesuffix(".md")
        pg_type = ""
        if p.exists():
            txt = p.read_text(encoding="utf-8", errors="replace")
            name = _fm_title(txt) or name
            tm = _re.search(r'^type:\s*(\S+)', txt, _re.MULTILINE)
            if tm:
                pg_type = tm.group(1).strip()
        letter = {"sources": "S", "entities": "E", "concepts": "C", "synthesis": "X"}.get(subdir) \
            or {"source": "S", "entity": "E", "concept": "C", "synthesis": "X"}.get(pg_type, "?")
        link = f"[{name}]({wiki_rel})"
        return f"[{letter}] {link}"

    created = []
    if _ctx()._current_source_page:
        created.append(_ctx()._current_source_page)
    created.extend(p for p in _ctx()._session_entity_pages if p != _ctx()._current_source_page)

    updated = [p for p in _ctx()._session_updated_pages if p not in created]

    # Skip if nothing was touched
    if not created and not updated:
        return

    lines = [f"## [{today}] {operation} | {title}", ""]
    lines.append(f"- **Operation**: {operation}")
    if _ctx()._current_inbox_path:
        raw_link = f"[R] [{_ctx()._current_inbox_path}](../{_ctx()._current_inbox_path})"
        lines.append(f"- **Source file**: {raw_link}")

    if created:
        lines.append(f"- **Documents created**: {', '.join(_tag(p) for p in created)}")

    if updated:
        lines.append(f"- **Documents updated**: {', '.join(_tag(p) for p in updated)}")

    tool_calls = _ctx()._session_tool_calls
    if tool_calls:
        lines.append("- **Tool calls**:")
        for _call in tool_calls:
            fn, arg, ok = _call[0], _call[1], _call[2]
            why = _call[3] if len(_call) > 3 else ""
            mark = "✓" if ok else "✗"
            # A bare ✗ says a call failed but not what to change, which makes the log
            # useless for the question it is most often asked: why did this ingest take
            # three attempts at one section? The reason is the whole answer.
            lines.append(f"  - {mark} `{fn}` {arg}" + (f" — {why}" if why else ""))

    incomplete = _ctx()._session_incomplete
    if incomplete:
        lines.append(f"- **Status**: Done, but incomplete — {len(incomplete)} listed "
                     f"name(s) never got a page: {', '.join(incomplete[:15])}"
                     f"{', ...' if len(incomplete) > 15 else ''}")
    else:
        lines.append("- **Status**: Done")

    _prepend_log("\n".join(lines))


# --- deferring the autolink to a background thread ----------------------------------
#
# Reported by a curation client deleting a duplicate paragraph from donald-trump.md:
# *"The call failed after a long wait. The tool may have run. The outcome is unknown."*
#
# The outcome was not unknown to the SERVER. `_replace_text` calls `_atomic_write` and
# only then `_autolink_now`, deliberately — a linking failure must not lose the text — so
# at 496,625 characters against 22,174 titles the edit was durable and snapshotted in
# history while the link pass ran on, and nginx answered before the route did. The client
# got a timeout for work that had entirely succeeded, which is the worst available reply:
# it cannot tell whether to retry, and on a page carrying several near-identical
# paragraphs a retry is how you delete a second one.
#
# **This is `/save`'s fix, one door along.** That route did its capture before answering,
# so a bookmarklet beacon sat behind a 44-second autolink, and the repair was to answer
# first and do the work on a thread. The argument is stronger here, because the write is
# ALREADY durable before the link runs: the reply ("Replaced N chars with M") does not
# depend on the linking having happened, so nothing is lost by sending it first.
#
# **An overlapping write and link costs LINKS, never TEXT, and that is the whole safety
# argument.** `_autolink` re-reads the page from disk rather than working from a snapshot,
# so a pass that starts before a later edit picks that edit up. The one real race is two
# writers reaching their final write together, and an edit's own `_atomic_write` is last,
# so the loser is the link pass — the page keeps every character and loses some links,
# which the next write or a relink repairs. Losing links is recoverable by construction;
# losing a paragraph is not. That is the same direction `_autolink_now` already fails in,
# where a raising link pass is logged and the write stands.
#
# Coalesced per page rather than serialized, because a cleanup client edits one page over
# and over: a request arriving while a pass is running marks that page dirty and the
# running pass goes round once more, instead of stacking a thread per edit.
_LINK_THREAD = "deferred-autolink"
_link_tl = threading.local()
_link_pending: "dict[str, bool]" = {}   # rel -> another pass is wanted after this one
_link_lock = threading.Lock()           # guards _link_pending ONLY — never held over a link


def _in_deferred_autolink() -> bool:
    """Is this thread inside a scope that collects pages instead of linking them?"""
    return getattr(_link_tl, "defer", None) is not None


@contextlib.contextmanager
def deferred_autolink():
    """Collect the pages written in this block and link them on a thread when it ends.

    For a caller that answers over HTTP and must not hold the connection open for a link
    pass over a very large page. The writes themselves are untouched and still go through
    `_atomic_write`, so the text is durable and revertable before this scope exits; only
    the linking moves.

    Deliberately **not** on `_tl`: `init_session()` resets that, and `/api/mcp/replace`
    calls `init_session()` inside the request, which would drop the scope half way
    through and link inline after all — the exact stall being removed. `title_map_sweep()`
    is thread-local for the same reason and the same precedent.

    Yields the list, so a caller that wants to know what was queued can read it.
    """
    prev = getattr(_link_tl, "defer", None)
    _link_tl.defer = []
    try:
        yield _link_tl.defer
    finally:
        queued = _link_tl.defer
        _link_tl.defer = prev
        reason = get_write_reason()
        for rel in dict.fromkeys(queued):
            _spawn_autolink(rel, reason)


def _spawn_autolink(rel: str, reason: str = "relink") -> None:
    """Link `rel` on a background thread, at most one pass per page at a time."""
    with _link_lock:
        if rel in _link_pending:
            # A pass is already running for this page. Mark it dirty rather than starting
            # a second: the running pass re-reads from disk, so one more round after it
            # covers this edit too, and a client editing one page repeatedly cannot stack
            # a thread per call.
            _link_pending[rel] = True
            return
        _link_pending[rel] = False
    threading.Thread(target=_autolink_worker, args=(rel, reason),
                     daemon=True, name=_LINK_THREAD).start()


def target_str_rel(p: Path) -> str:
    """The wiki-relative path `_link_pending` is keyed by, or "" if p is outside the wiki."""
    try:
        return p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
    except (OSError, ValueError):
        return ""


def _mark_link_dirty(rel: str) -> None:
    """Ask the deferred worker for this page to go round once more.

    Only meaningful while a worker holds `rel`: a lost compare-and-swap inside a DEFERRED
    pass is retried from the fresh text, which is what keeps the links. A lost CAS in an
    inline pass has no worker to ask, and the page then keeps its text and waits for the
    next write or a relink — the stated trade, and the cheap direction to be wrong in.
    """
    if not rel:
        return
    with _link_lock:
        if rel in _link_pending:
            _link_pending[rel] = True


def _autolink_worker(rel: str, reason: str = "relink") -> None:
    """Run deferred link passes for one page until nothing more is wanted.

    The `finally` is load-bearing rather than tidiness: leave `rel` in `_link_pending` and
    `_spawn_autolink` will never start another pass for that page, so it silently stops
    being linked for the life of the process — the leaked-dedupe-key failure the job queue
    already documents, where the release is the risky half and not the guard.
    """
    try:
        while True:
            try:
                with write_reason(reason or "relink"):
                    linked = _autolink({"path": f"wiki/{rel}"})
                if linked:
                    log.info("deferred autolink: %s — %s", rel, linked)
            except Exception:
                # Never die quietly: a dead worker that left its marker behind looks
                # exactly like a running one. The page is saved either way.
                log.exception("deferred autolink failed for %s", rel)
            with _link_lock:
                if not _link_pending.get(rel):
                    _link_pending.pop(rel, None)
                    return
                _link_pending[rel] = False      # consume the dirty flag, go round once
    finally:
        with _link_lock:
            _link_pending.pop(rel, None)


def _autolink_now(p: Path) -> None:
    """Link a page the moment it is written, rather than only at done().

    Autolink used to run once, in _post_process_session. Everything written before that
    sat unlinked on disk for the rest of the ingest — half an hour on a large one — so
    anyone opening the page, or diffing it against history, saw plain text where the
    previous revision had links, and an ingest that never reached done() left it that way.
    Re-running at done() is still needed for titles created later in the session; doing it
    here as well costs ~0.065s a page now that the autolinker skips titles that cannot
    match, and means the page on disk is never in the unlinked state.
    """
    try:
        rel = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
    except (OSError, ValueError) as e:
        log.warning("autolink after write failed for %s: %s", p, e)
        return
    if _in_deferred_autolink():
        _link_tl.defer.append(rel)
        return
    try:
        _autolink({"path": f"wiki/{rel}"})
    except (OSError, ValueError) as e:
        log.warning("autolink after write failed for %s: %s", p, e)


def _post_process_session() -> None:
    """Run once when done() is called: patch sources: frontmatter, autolink all
    created/updated pages, re-inject ## Sources sections, rebuild index."""
    import re as _re

    all_pages = list(dict.fromkeys(_ctx()._session_entity_pages + _ctx()._session_updated_pages))

    # Ensure _current_source_page is in sources: for all entity/concept pages touched this session.
    if _ctx()._current_source_page:
        for wiki_rel in list(dict.fromkeys(_ctx()._session_entity_pages + _ctx()._session_updated_pages)):
            ep_path = WIKI_DIR / wiki_rel
            if not ep_path.exists():
                continue
            try:
                ep_content = ep_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            src_m = _re.search(r"^sources:\s*\[([^\]]*)\]", ep_content, _re.MULTILINE)
            if src_m:
                existing = [s.strip().strip('"').strip("'") for s in src_m.group(1).split(",") if s.strip().strip('"').strip("'")]
                if _ctx()._current_source_page in existing:
                    continue
                new_src_str = ", ".join(fm_quote(s) for s in [_ctx()._current_source_page] + existing)
                ep_content = _re.sub(r"^sources:\s*\[[^\]]*\]", f"sources: [{new_src_str}]", ep_content, flags=_re.MULTILINE)
            else:
                # sources: field missing entirely — insert before the closing --- of frontmatter
                fm_match = _re.match(r"^---\s*\n.*?\n(---\s*\n)", ep_content, _re.DOTALL)
                if not fm_match:
                    continue
                insert_at = fm_match.start(1)
                ep_content = ep_content[:insert_at] + f'sources: ["{_ctx()._current_source_page}"]\n' + ep_content[insert_at:]
            ep_content = ep_content.replace("<!-- WARNING: no sources cited — update sources: frontmatter -->\n\n", "")
            _atomic_write(ep_path, ep_content)
            log.debug("post_process: added %s to sources: of %s", _ctx()._current_source_page, wiki_rel)

    # Autolink all pages touched this session (all entities now exist, so all titles resolve).
    for wiki_rel in all_pages:
        _autolink({"path": f"wiki/{wiki_rel}"})

    # Re-inject ## Sources on all entity/concept pages touched this session.
    for wiki_rel in list(dict.fromkeys(_ctx()._session_entity_pages + _ctx()._session_updated_pages)):
        ep_path = WIKI_DIR / wiki_rel
        if not ep_path.exists():
            continue
        try:
            ep_content = ep_path.read_text(encoding="utf-8", errors="replace")
            new_content = _inject_sources_section(ep_content, ep_path)
            if new_content != ep_content:
                _atomic_write(ep_path, new_content)
        except OSError:
            continue

    _rebuild_index({})


_DONE_REFUSAL_LIMIT = 2


#: A heading line and everything under it, up to the next heading. The NAME is not in the
#: pattern: which headings are the lookup lists is `_norm_heading`'s question, asked once
#: below, rather than a second spelling of the section names.
#: The lookahead recognises the same heading shapes the capture does, deliberately: with
#: `[ \t]` required after the hashes a `##Concepts` written without a space would not END
#: the previous section, so its rows would be read as part of that one.
_LOOKUP_SECTION_SPLIT_RE = r"^(#{1,6}[ \t]*\S.*?)[ \t]*$(.*?)(?=^#{1,6}[ \t]*\S|\Z)"


def lookup_list_rows(text: str) -> "list[str]":
    """Every row of a source page's lookup lists, flattened. `lookup_list_sections` grouped.

    The flat view is what `_listed_names` wants — it dedupes names across both lists and
    does not care which one a name came from. A caller reasoning about the SHAPE of a list
    wants the grouped one; see that function for why.
    """
    return [r for _, rows in lookup_list_sections(text) for r in rows]


def lookup_list_sections(text: str) -> "list[tuple[str, list[str]]]":
    """Each of a source page's `## Entities` / `## Concepts` lists and its rows, in page
    order, whatever shape the model wrote them in.

    **Reported as *"the concept list generated at ingest is lower case again"*, and the
    guard was there — it just could not see the list.** Three places read these two
    sections and each had its own idea of what a row is, all three matching `-`, `*` or `+`
    and nothing else:

      `create_file`'s lowercase check   the refusal the report is about
      `_listed_names`                   what `done()` demands pages for, and the
                                        progress counter
      `sort_lookup_lists`               the alphabetizing

    So a list the model wrote as `1. climate policy`, as a table, or as bare lines was
    invisible to all three at once: **no refusal, no pages demanded, no sorting** — and the
    page is immutable afterwards, so the lowercase list is permanent. Measured on the four
    shapes a model actually writes: bullets were caught, numbered lists, tables and bare
    lines walked straight through.

    This is `_TL_BULLET_RE`'s lesson in the other half of the file, word for word:
    **reading a list and writing one are different jobs**, so the reader has to accept every
    shape the list arrives in, because anything it does not match is filed as prose and goes
    not merely unsorted but unchecked.

    A **bare line counts only when the section has no marked rows at all.** With bullets
    present an unmarked line is a continuation or an introductory sentence, and counting it
    would make the lowercase check cry wolf on "the following concepts appear:" — the
    not-crying-wolf constraint every check here is built around. The length cap is the same
    discriminator `_is_lookup_row` uses: a name is short, a sentence is not.
    """
    out: "list[tuple[str, list[str]]]" = []
    # **The rows were unified and the SECTION match was not, which is how this came back.**
    # The pattern interpolated the literal name with no IGNORECASE and no tolerance for
    # trailing punctuation or emphasis, so `## concepts`, `## Concepts:` and
    # `## **Concepts**` found nothing at all — while `sort_lookup_lists`, asking
    # `_norm_heading(...) in _LOOKUP_LIST_SECTIONS`, saw every one of them. Two readers of
    # one thing disagreeing about what it is, one level up from the bug that produced this
    # function.
    #
    # And the correlation is what makes it the reported shape rather than a theoretical
    # one: a model that lowercases every name in the list is the same model that writes the
    # HEADING lowercase, so the variant most likely to carry the defect was the variant the
    # check could not see. `_norm_heading` exists for exactly this — its own docstring says
    # treating such headings as different "is how a page ends up with 'Key Policies' and
    # 'Key Policies:' side by side".
    for m in re.finditer(_LOOKUP_SECTION_SPLIT_RE, text, re.MULTILINE | re.DOTALL):
        if _norm_heading(m.group(1).lstrip("#").strip()) not in _LOOKUP_LIST_SECTIONS:
            continue
        lines = m.group(2).splitlines()
        marked, bare = [], []
        for line in lines:
            s = line.strip()
            if not s:
                continue
            b = re.match(r"^[-*+]\s+(.*\S)", s) or re.match(r"^\d+[.)]\s+(.*\S)", s)
            if b:
                marked.append(b.group(1))
                continue
            if s.startswith("|"):
                # A table: the first cell is the name. The separator row is skipped, and so
                # is a header whose first cell is the column's label rather than a name.
                cells = [c.strip() for c in s.strip("|").split("|")]
                if not cells or not cells[0]:
                    continue
                if set(cells[0]) <= set("-: "):
                    continue
                if _norm_heading(cells[0]) in ("name", "entity", "concept", "names",
                                               "entities", "concepts", "term", "subject"):
                    continue
                marked.append(cells[0])
                continue
            if len(s) <= 80 and not re.match(r"^#{1,6}\s", s):
                bare.append(s)
        rows: "list[str]" = []
        for raw in (marked or bare):
            name = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", raw)      # already autolinked
            name = re.sub(r"\*\*(.+?)\*\*", r"\1", name).strip().rstrip(".")
            if name:
                rows.append(name)
        if rows:
            out.append((_norm_heading(m.group(1).lstrip("#").strip()), rows))
    return out


def _listed_names(ctx) -> list:
    """Deduped names from the source page's ## Entities / ## Concepts lists.

    Shared by done()'s completeness check and the progress counter, so the two can never
    disagree about what the ingest committed to.
    """
    if not ctx._current_source_page:
        return []
    src = WIKI_DIR / ctx._current_source_page
    if not src.exists():
        return []
    try:
        text = src.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    # One reader for both lists, shared with create_file's lowercase check — so what this
    # ingest is held to and what the write path refused cannot disagree about which rows
    # exist. Each had its own bullet-only pattern, and a numbered or unmarked list was
    # invisible to both.
    names, seen = [], set()
    for name in lookup_list_rows(text):
        if name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def _ingest_progress() -> str:
    """A line to log about how far through the listed pages this ingest is, or "".

    An ingest is a long series of writes with no indication of how many are left; the
    source page's Entities and Concepts lists say exactly how many there will be, and
    done() already computes what is still outstanding. Same numbers, reported as it goes
    rather than only when refusing at the end.

    Only when the count actually moves. The first write of an ingest is the source page
    itself — the page that *holds* the list rather than one of the names on it — so it
    cannot advance anything, and reporting "0/21 done" right after a successful create
    reads as a bug. That moment is instead the one where the total first becomes known,
    so it says so. Repeats are dropped for the same reason: a write to a page that is not
    on the list, or a second write to one already counted, leaves the number where it was.
    """
    ctx = _ctx()
    if not ctx._current_inbox_path:
        return ""
    try:
        total = len(_listed_names(ctx))
        if not total:
            return ""
        to_update, to_create = _unhandled_listed_pages(ctx)
        done = total - len(to_update) - len(to_create)
    except (OSError, ValueError):
        return ""
    if ctx._session_progress_last is None:
        ctx._session_progress_last = done
        return f"ingest: {total} listed page(s) to handle" + (
            f", {done} already done" if done else "")
    if done == ctx._session_progress_last:
        return ""
    ctx._session_progress_last = done
    return f"ingest progress: {done}/{total} listed pages done"


def _unhandled_listed_pages(ctx) -> tuple:
    """Names listed in the source page's ## Entities / ## Concepts that this session did
    not handle. Returns (to_update, to_create).

    to_update: name already has a page, but no write to it this session.
    to_create:  name has no page at all.

    Both are violations of the same commitment — Steps 5 and 6 say every listed name gets
    a page created or updated, and the page-worthiness judgement belongs in Step 3 where
    the list is written. An earlier version reported only to_update, on the theory that
    skipping a create was a legitimate call; that let an ingest list six concepts, create
    one, and pass, leaving five names on the source page with nothing behind them.
    """
    names = _listed_names(ctx)
    if not names:
        return [], []
    by_key = {t.lower(): rel for t, rel in _build_title_map()}
    written = set(ctx._session_entity_pages) | set(ctx._session_updated_pages)
    to_update, to_create = [], []
    for name in names:
        # Same resolver lookup_titles uses. A title-only check here would keep demanding a
        # page that already exists under this name's slug, and done() would refuse an
        # ingest that had nothing left to do.
        rel = _resolve_page(name, by_key)
        if not rel:
            to_create.append(name)
            continue
        if rel == ctx._current_source_page or rel.startswith("sources/"):
            continue
        if rel not in written:
            to_update.append((name, rel))
    return to_update, to_create


def _inbox_fetch_failed(ctx) -> bool:
    """True if this ingest's raw file is marked fetch_failed — there is nothing to ingest.

    serve.py's on_done already refuses to mark such an article wikified, and done()'s
    `ingested` derivation already reports 0 for it. The COMPLETENESS guards did not know
    about it, so a fetch-failed article deadlocked: nothing to read means no source page
    and no entity pages, which is exactly the shape "you did no work" is looking for.

    Observed: the agent called done() saying the raw file had fetch_failed, was refused
    with "this ingest created a source page but no entity or concept pages" — a source
    page it had not created and could not create — and called done() again, to the same
    answer. Two rounds spent, and the refusal was making a false statement about what the
    session had done. There is no move that satisfies it, which is principle 4's worst
    case: a guard demanding work that cannot be performed.
    """
    if not ctx._current_inbox_path:
        return False
    raw = RAW_DIR / Path(ctx._current_inbox_path).name
    try:
        text = raw.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return False
    for line in m.group(1).splitlines():
        if line.startswith("fetch_failed:"):
            return line.split(":", 1)[1].strip().strip('"\'').lower() in ("true", "yes", "1")
    return False


def _done(args: dict) -> str:
    ctx = _ctx()

    # An ingest that produced only a source page did not do the job: Steps 5-7 build
    # the entity/concept pages that make the knowledge cross-linked and findable.
    # Instructions alone do not reliably enforce this, so refuse done() here.
    # Nothing was fetched, so there is nothing to ingest and no work to demand. Checked
    # before the completeness guards below, all of which are looking for the shape this
    # legitimately has: no source page, no entity pages, no listed names.
    _fetch_failed = _inbox_fetch_failed(ctx)
    if _fetch_failed:
        log.info("done(): %s has fetch_failed — nothing to ingest, accepting",
                 ctx._current_inbox_path)

    if ctx._current_inbox_path and not _fetch_failed:
        touched = [p for p in (ctx._session_entity_pages + ctx._session_updated_pages)
                   if not p.startswith("sources/")]

        # No source page means nothing can be attributed: the sources: merge in
        # _update_file and the repair pass in _post_process_session are both keyed off
        # _current_source_page, so any page written this session records no provenance.
        if touched and not ctx._current_source_page and ctx._done_refusals < _DONE_REFUSAL_LIMIT:
            ctx._done_refusals += 1
            log.warning("done() refused (%d/%d): %d page(s) written with no source page for %s",
                        ctx._done_refusals, _DONE_REFUSAL_LIMIT, len(touched), ctx._current_inbox_path)
            return (
                "Error: done() refused — you updated pages this ingest but never established a "
                "source page, so none of them record where the information came from.\n\n"
                "Create the source page for this raw file with create_file (wiki/sources/...), "
                "then call done(). The sources: frontmatter is filled in automatically once it "
                "exists. If create_file says the page already exists for this raw source, it has "
                "been adopted and you can call done()."
            )

        if not touched and ctx._done_refusals < _DONE_REFUSAL_LIMIT:
            ctx._done_refusals += 1
            log.warning("done() refused (%d/%d): ingest touched no entity/concept pages",
                        ctx._done_refusals, _DONE_REFUSAL_LIMIT)
            # Say what the session actually did. This claimed "created a source page"
            # unconditionally, so an ingest that had created nothing at all was told about
            # a page it had not written — and pointed at that page's lists for its next
            # move. A refusal that misdescribes the session cannot be acted on.
            _did = ("created a source page but no entity or concept pages"
                    if ctx._current_source_page else
                    "created no pages at all — no source page, no entity or concept pages")
            _where = ("the '## Entities' and '## Concepts' lists in the source page you "
                      "just created" if ctx._current_source_page else
                      "the raw file and write the source page first (create_file, "
                      "wiki/sources/...), whose '## Entities' and '## Concepts' lists then "
                      "name the pages to make")
            return (
                f"Error: done() refused — this ingest {_did}. An ingest is not complete "
                f"until Steps 5 and 6 are done.\n\n"
                f"Go back to {_where}. You already applied the page-worthiness test when "
                "you wrote those lists, so every name on them gets a page. For EACH name:\n"
                "  1. Call lookup_titles to see whether it already has a page.\n"
                "  2. If it does, read that page and update_file it to incorporate this source.\n"
                "  3. If it does not, create_file a new page for it.\n\n"
                "Do this now, then call done()."
            )

        # The source page's own ## Entities / ## Concepts lists are a commitment: the
        # schema says every name on them gets a page created or updated. Verify it,
        # rather than trusting that Steps 5-6 were actually carried out for each one —
        # an ingest that names a subject and then never updates that subject's existing
        # page silently drops exactly the knowledge it was run to capture.
        _to_update, _to_create = _unhandled_listed_pages(ctx)
        _total = len(_listed_names(ctx))
        _handled = _total - len(_to_update) - len(_to_create)
        # A refusal only counts against the cap if nothing was handled since the last one.
        # The cap exists to break an unproductive loop, and an ingest that did more work
        # between refusals is not looping — it is finishing a long list and calling done()
        # early on the way. Twelve outstanding names take twenty-odd rounds, so a fixed two
        # strikes was being spent by an agent that was still working, which then passed
        # through "incomplete" with half the list undone. Progress is monotonic and bounded
        # by the total, so forgiving those cannot loop forever: stop working and the
        # refusals start counting again.
        _progressed = (ctx._done_progress_mark is not None
                       and _handled > ctx._done_progress_mark)
        if (_to_update or _to_create) and (_progressed or ctx._done_refusals < _DONE_REFUSAL_LIMIT):
            if _progressed:
                log.warning("done() refused (progress since last refusal: %d -> %d of %d, "
                            "not counted against the limit): %d need updating, %d need creating",
                            ctx._done_progress_mark, _handled, _total,
                            len(_to_update), len(_to_create))
            else:
                ctx._done_refusals += 1
                log.warning("done() refused (%d/%d): %d listed name(s) need updating, %d need creating: %s",
                            ctx._done_refusals, _DONE_REFUSAL_LIMIT, len(_to_update), len(_to_create),
                            ", ".join([n for n, _ in _to_update[:5]] + _to_create[:5]))
            ctx._done_progress_mark = _handled
            _parts = []
            if _to_update:
                # This is the moment the agent re-plans, so it is the moment the routing has
                # to be right — and it used to say "read_section the section you are
                # changing" for every page at any size. An observed ingest followed
                # lookup_titles' route for its first two pages, hit this refusal, and then
                # read_section'd all four remaining ones; one of those it had ALREADY read in
                # full nine rounds earlier, so the round was spent fetching what it held.
                #
                # The routing now comes from _write_route, which is the same answer
                # lookup_titles gives, so following one reply cannot contradict the other.
                _rows = [f"  - {name} → wiki/{rel} [{_write_route(rel)[1]}]"
                         for name, rel in _to_update[:15]]
                _parts.append(
                    "These already have a page you did not update. Each says how to reach "
                    "it; fold this source into the section it belongs in:\n"
                    + "\n".join(_rows) + f"\n\n{ROUTE_LEGEND}")
            if _to_create:
                _parts.append(
                    "These have no page yet — create_file one for each:\n"
                    + "\n".join(f"  - {name}" for name in _to_create[:15]))
            _body = "\n\n".join(_parts)
            return (
                f"Error: done() refused — {_handled} of {_total} listed names are done, "
                f"{len(_to_update) + len(_to_create)} still are not. That list is a "
                "commitment: whether a name deserves a page is decided when you write the "
                "list in Step 3, not here. A listed name with no page behind it shows up on "
                f"the source page as plain text that goes nowhere.\n\n{_body}\n\n"
                "Work through them and then call done()."
            )

        # The refusal cap above exists so a source with a genuinely long entity list (a
        # Wikipedia page naming forty people) can't loop forever — but letting done()
        # through at that point must not look identical to a real completion. Record what
        # is still outstanding so _auto_write_log_entry can put it in the log, where it's
        # visible instead of silently dropped.
        if _to_update or _to_create:
            log.warning("done() allowed through incomplete (refusal cap reached): "
                        "%d name(s) still need updating, %d still need creating: %s",
                        len(_to_update), len(_to_create),
                        ", ".join([n for n, _ in _to_update[:5]] + _to_create[:5]))
            ctx._session_incomplete = [n for n, _ in _to_update] + list(_to_create)

    # Whether the raw file got ingested is not something to ask the model for. It is an
    # optional boolean twenty-odd rounds after the work happened, nothing in the reply
    # tells the model it was forgotten, and the only visible consequence is on a web page
    # it never sees: serve.py's on_done looks for __ingested__:1 and otherwise leaves the
    # article sitting unwikified in the reading list. Observed exactly that, on a run
    # where every round was served by the fallback model.
    #
    # done() already knows. The session is processing an inbox file and has a source page
    # for it — and the refusals above guarantee both, since an ingest that wrote pages
    # without establishing a source page never gets here. That is the schema's own rule
    # for the flag ("true only if a wiki source page was created in this session"), so
    # derive it and keep the argument as a backstop, exactly as ensure_h1 fills in an H1
    # rather than demanding one.
    #
    # A raw file with fetch_failed or no article content still reports 0: the model
    # correctly creates no source page for it, so there is nothing to derive from.
    _derived = bool(ctx._current_inbox_path and ctx._current_source_page)
    if _derived and not args.get("ingested"):
        log.info("done(): ingested not set by the model, derived from the source page "
                 "%s for %s", ctx._current_source_page, ctx._current_inbox_path)
    ingested = "1" if (args.get("ingested") or _derived) else "0"
    return _DONE_SENTINEL + ingested + "|" + args.get("summary", "")


_index_fingerprint = None


def _index_inputs_fingerprint() -> tuple:
    """(file count, newest mtime) over everything the index is built from.

    Stat-only, so it costs milliseconds against the seconds a rebuild costs — which is the
    whole point: it is cheap enough to check before every rebuild and decide there is
    nothing to do. mtime-based rather than a dirty flag set by _atomic_write, so a page
    changed by another process or edited on disk still invalidates it.
    """
    count = 0
    newest = 0.0
    for d, pattern in ((WIKI_DIR, "**/*.md"), (RAW_DIR, "*")):
        if not d.is_dir():
            continue
        for f in d.glob(pattern):
            try:
                if not f.is_file() or ".history" in f.parts:
                    continue
                count += 1
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                continue
    return count, newest


def first_desc_line(text: str) -> str:
    """The page's first line of prose, links flattened, truncated to 120 chars.

    Shared by _rebuild_index and the /api/wiki/.../preview endpoint behind the
    hover cards, so an entry in the index and the card you get hovering a link to
    the same page cannot say different things.
    """
    in_fm, fm_done = False, False
    for line in text.splitlines():
        if line.strip() == "---":
            if not in_fm:
                in_fm = True
            elif not fm_done:
                fm_done = True
            continue
        if not fm_done:
            continue
        s = line.strip()
        if s and not s.startswith("#"):
            # Flatten links to their text, then truncate. The line is lifted verbatim
            # from a page's prose, where the autolinker wrote every link relative to
            # THAT page's directory — `../entities/cnn.md` from wiki/entities/. Copied
            # into wiki/index.md those resolve outside the wiki entirely, and there
            # were 5,900 of them on the real wiki, regenerated on every ingest, so no
            # repair pass could ever win. Truncating first made it worse: 120
            # characters routinely lands inside a URL and leaves `[White House](../ent`
            # on the page as literal text.
            # Nothing is lost — the entry already links to the page itself, and a
            # one-line blurb is not where cross-references belong.
            return _MD_LINK_RE.sub(r"\1", s)[:120]
    return ""


def _rebuild_index(args: dict) -> str:
    """Rebuild wiki/index.md, subdirectory indexes, and raw/index.md.

    Skips the work when nothing has changed since the last rebuild. At ~6,900 pages a
    rebuild reads every file and takes ~8s, and it is called from many places that can
    follow each other closely — _post_process_session, then the wikify completion path
    twice, then whatever the UI does — so one ingest was paying it three times in 32
    seconds for an identical result, and an inbox action was paying it inside the request.
    """
    global _index_fingerprint
    import re
    _t0_rebuild = time.time()

    # Name the caller. This is called from a dozen places across two modules and several
    # threads, and a bare "rebuild_index: done" line gives no way to tell a necessary
    # rebuild from a redundant one when they show up seconds apart in the log.
    try:
        _caller = sys._getframe(1).f_code.co_name
    except (AttributeError, ValueError):
        _caller = "?"

    _fp = _index_inputs_fingerprint()
    if _fp == _index_fingerprint:
        log.debug("rebuild_index: skipped for %s, nothing changed (%.2fs to check)",
                  _caller, time.time() - _t0_rebuild)
        return "Index already up to date — nothing changed since the last rebuild."

    def parse_title_updated(text: str) -> tuple[str, str]:
        m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        title = updated = ""
        if m:
            for line in m.group(1).splitlines():
                if line.startswith("title:") and not title:
                    title = line.split(":", 1)[1].strip().strip('"')
                elif line.startswith("updated:") and not updated:
                    updated = line.split(":", 1)[1].strip().strip('"')
        return title, updated

    sections = [("Sources", "sources"), ("Entities", "entities"),
                ("Concepts", "concepts"), ("Synthesis", "synthesis")]
    today = __import__("datetime").date.today().isoformat()
    blocks = []

    for heading, subdir in sections:
        d = WIKI_DIR / subdir
        entries = []
        if d.is_dir():
            for f in sorted(d.glob("*.md")):
                if f.name == "index.md":
                    continue
                text = f.read_text(encoding="utf-8", errors="replace")
                title, updated = parse_title_updated(text)
                title   = title or f.stem
                updated = updated or today
                desc    = first_desc_line(text)
                line    = f"- [{title}]({subdir}/{f.name})"
                if desc:
                    line += f" — {desc}"
                line += f" *(updated: {updated})*"
                entries.append((title.lower(), line))
        entries.sort(key=lambda x: x[0])
        block = f"## {heading}\n\n"
        block += ("\n".join(e for _, e in entries) if entries
                  else f"_No {subdir} pages yet._")
        blocks.append(block)

    index_path = WIKI_DIR / "index.md"
    existing   = index_path.read_text(encoding="utf-8") if index_path.exists() else ""
    # Separate YAML frontmatter (if any) from the prose body.
    fm_match = re.match(r"^(---\s*\n.*?\n---\s*\n)", existing, re.DOTALL)
    frontmatter = fm_match.group(1) if fm_match else ""
    body = existing[len(frontmatter):]
    cut = body.find("\n## ")
    prose = (body[:cut].rstrip() if cut != -1 else body.rstrip())
    # Strip trailing horizontal rules that accumulate across rebuilds
    prose = re.sub(r"(\n\s*---\s*)+$", "", prose).strip()
    # Update or inject the Last updated timestamp in prose
    if "_Last updated:" in prose:
        prose = re.sub(r"_Last updated: \d{4}-\d{2}-\d{2}_", f"_Last updated: {today}_", prose)
    elif prose:
        prose += f"\n\n_Last updated: {today}_"
    else:
        prose = f"# Wiki Index\n\n_Last updated: {today}_"
    _atomic_write(index_path, frontmatter + prose + "\n\n---\n\n" + "\n\n---\n\n".join(blocks) + "\n")

    # Per-subdirectory wiki index files
    section_blocks = dict(zip([s for _, s in sections], blocks))
    for heading, subdir in sections:
        d = WIKI_DIR / subdir
        if not d.is_dir():
            continue
        sub_index = d / "index.md"
        existing_sub = sub_index.read_text(encoding="utf-8") if sub_index.exists() else ""
        # Find the generated block by locating the first --- divider or ## heading
        cut_sub = -1
        for pat in (f"\n---\n\n## {heading}", f"\n\n---\n\n## {heading}", f"\n## {heading}"):
            cut_sub = existing_sub.find(pat)
            if cut_sub != -1:
                break
        if cut_sub != -1:
            prose_sub = existing_sub[:cut_sub].rstrip()
        else:
            prose_sub = existing_sub.rstrip()
        # Strip any trailing --- accumulated from prior rebuilds
        prose_sub = re.sub(r"(\n\s*---\s*)+$", "", prose_sub).strip()
        if not prose_sub:
            prose_sub = f"# {heading}\n\n_Last updated: {today}_"
        elif "_Last updated:" in prose_sub:
            prose_sub = re.sub(r"_Last updated: \d{4}-\d{2}-\d{2}_", f"_Last updated: {today}_", prose_sub)
        else:
            prose_sub += f"\n\n_Last updated: {today}_"
        block_local = section_blocks[subdir].replace(f"({subdir}/", "(")
        _atomic_write(sub_index, prose_sub + "\n\n---\n\n" + block_local + "\n")

    # raw/index.md — parallel to wiki subdirectory indexes
    raw_entries = []
    for f in sorted(RAW_DIR.iterdir()):
        if not f.is_file() or f.name == "index.md" or f.name.startswith("."):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
            meta: dict = {}
            if m:
                for line in m.group(1).splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        meta[k.strip()] = v.strip().strip('"').strip("'")
            title      = meta.get("title") or f.stem.replace("-", " ").title()
            added      = meta.get("added", "")
            wikified   = meta.get("wikified", "false").lower() == "true"
            wiki_page  = meta.get("wiki_page", "")
            status     = "✓" if wikified else "—"
            wiki_link  = f"[wiki](../wiki/{wiki_page})" if wiki_page else ""
            raw_entries.append(f"| [{f.name}]({f.name}) | {title} | {added} | {status} | {wiki_link} |")
        except Exception:
            raw_entries.append(f"| [{f.name}]({f.name}) | | | | |")

    raw_index_path = RAW_DIR / "index.md"
    raw_header = (
        f"# Raw Sources\n\n_Last updated: {today}_\n\n"
        "| File | Title | Added | Wikified | Wiki Page |\n"
        "|------|-------|-------|----------|-----------|\n"
    )
    _atomic_write(raw_index_path, raw_header + "\n".join(raw_entries) + "\n")

    total = sum(
        sum(1 for f in (WIKI_DIR / s).glob("*.md") if f.name != "index.md")
        for _, s in sections if (WIKI_DIR / s).is_dir()
    )
    raw_total = len(raw_entries)
    # Fingerprint AFTER writing, so the index files this call just wrote are part of the
    # recorded state — otherwise the next call would see their new mtimes as a change and
    # rebuild again, which is the loop this is here to stop.
    _index_fingerprint = _index_inputs_fingerprint()
    log.debug("rebuild_index: done for %s in %.1fs (%d wiki pages, %d raw files)",
              _caller, time.time() - _t0_rebuild, total, raw_total)
    return (f"Rebuilt wiki/index.md ({total} pages), subdirectory indexes, "
            f"and raw/index.md ({raw_total} raw files).")


_HEAL_SUBDIRS = ("sources", "entities", "concepts", "synthesis")
_READER_URL_RE = re.compile(r"about:reader\?url=[^\s\"'<>)\]]+", re.IGNORECASE)


def strip_self_links(page: "Path", text: str) -> "tuple[str, int, int]":
    """**A page must never link to its own file.** Returns (text, stripped, refragmented).

    Reported by an MCP client doing a real cleanup, confirmed on two live pages
    (Education and Labor) and removed by hand on both: *"if the surviving page mentions
    the old name ('also the Labor Department'), the merge links that phrase to the page
    itself with a bare relative path. When the page is then renamed, that link breaks."*

    **The reported cause was the autolinker and it is not** — measured before changing
    anything: `_autolink` already excludes a page's own title AND its aliases, so a page
    whose body names itself is left as prose. The self-link is made by `merge_page`'s
    repoint loop. The survivor legitimately linked to the loser; the merge repoints every
    link that pointed at the loser, the survivor's own link is one of them, and it comes
    back pointing at the survivor.

    **Why two of these sat on a live wiki unnoticed**, which is the part worth keeping:
    `os.path.relpath` to a sibling is a BARE filename, so the merge wrote
    `](department-of-labor.md)`, which resolves perfectly well while the page keeps that
    name. `/wiki/lint` only reports links that do not resolve, so there was nothing to
    see until a rename moved the file and turned a useless link into a broken one.

    Two shapes, two answers, and the distinction is the whole function:

    - **No fragment → strip to plain text.** The link goes nowhere a reader is not
      already, so it is noise; it is also noise that breaks. Same answer `rename_page`
      already gives a link whose display text was the old title.
    - **With a fragment → keep the fragment alone** (`](#timeline)`). A link to one's own
      section is real navigation, so stripping it would lose something — but a bare
      fragment is both correct and rename-proof, which repointing the path would not be.
      Fixing it rather than repointing it is what stops this coming back on the NEXT
      rename.
    """
    stripped = refrag = 0
    try:
        me = page.resolve()
    except OSError:
        return text, 0, 0

    def _fix(m):
        nonlocal stripped, refrag
        label, target = m.group(1), m.group(2)
        if not target or target.startswith(("http", "#", "mailto")):
            return m.group(0)
        path_part, _, frag = target.partition("#")
        if not path_part:
            return m.group(0)
        try:
            if (page.parent / path_part).resolve() != me:
                return m.group(0)
        except OSError:
            return m.group(0)
        if frag:
            refrag += 1
            return f"[{label}](#{frag})"
        stripped += 1
        return label

    return _MD_LINK_RE.sub(_fix, text), stripped, refrag


def merge_page(loser_rel: str, survivor_rel: str, extra_aliases=(),
               force: bool = False, dry_run: bool = False, carry: bool = False,
               strict_summary: bool = False) -> dict:
    """Fold one page into another. See _merge_page_impl for the detail."""
    with write_reason("merge"):
        return _merge_page_impl(loser_rel, survivor_rel, extra_aliases, force, dry_run,
                                carry, strict_summary)


# Where a carried line goes, given the section it came from. Returning the survivor's own
# heading rather than the loser's matters: the two pages name the same section differently
# ("Positions" against "Political Stances") far more often than they agree, and appending
# under the loser's name would create a second section for one subject — the exact failure
# `append_section` already reports rather than refuses.
def _carry_destination(surv_body: str, loser_section: str) -> "str | None":
    want = _norm_heading(loser_section)
    for _lvl, name in _page_section_names(surv_body):
        if _norm_heading(name) == want:
            return name
    return None


_CARRY_TODO_FM = "merge: summary needs rewriting"
_CARRY_TODO_RE = re.compile(r"^\*\*TODO — merged from [^\n]*\*\*$", re.MULTILINE)


# **A leading underscore marks a tag as machinery, not subject matter.** `_todo` is the
# first; the namespace is the point — *"maybe special case '_todo' or other underscores so
# we can build some utility for the future"* — so the next one costs a name and nothing
# else.
#
# These are real tags: `_collect_tags` sees them, the tag pages list them, and
# `/wiki/tags/_todo` is the whole point of having one. What they must never do is reach
# `orientation_message`'s "prefer tags from this list", because that list is the wiki's
# vocabulary as offered to every future ingest. The backticked-tag episode is the precedent
# and the mechanism is identical — a value read back as input becomes self-reinforcing — so
# the model would start tagging unrelated pages `_todo` and the one listing this exists to
# produce would fill with noise. Break the loop, not the value.
#
# A prefix rather than a list, because a list is a second place to forget: a utility tag
# added next month is excluded the moment it is named, with nothing to keep in step.
_UTILITY_TAG_PREFIX = "_"
_TODO_TAG = "_todo"


def is_utility_tag(tag: str) -> bool:
    """True for a tag that marks machinery rather than subject matter — see
    `_UTILITY_TAG_PREFIX`. Normalizes first, so a tag the model wrapped in backticks or
    quotes is still recognised."""
    return norm_tag(tag).startswith(_UTILITY_TAG_PREFIX)


def set_utility_tag(path: str, tag: str = _TODO_TAG, on: bool = False) -> dict:
    """Add or remove a utility tag in a page's frontmatter, without rewriting the page.

    **`merge_page --carry` declares a temporary state and nothing could undeclare it at the
    sizes where it most applies.** Reported by a curation client finishing a cleanup: *"6
    pages still carry the _todo tag even though their text is clean: Tariffs (51k), Midterm
    Elections (61k), Trade War (40k), Data Centers (36k)… On the other 16, I cleared the tag
    by rewriting the whole page. These six are too big for that, and the server can only
    change the tag through a whole-page rewrite."*

    That is this file's ratchet shape once more, in the metadata: the marker's whole
    justification is that it is *"a declared, listable, temporary state"*, and temporary
    means there is an exit. A 61,000-character page's exit was a 61,000-character write
    whose autolink pass is the thing `cite_sources` exists to avoid — so in practice the
    biggest pages, which are exactly the ones a `--carry` merge lands on, kept the tag for
    ever and the listing the tag exists to produce filled with pages that are already done.

    `cite_sources`' shape exactly: the body is never touched, only the `tags:` line, so the
    cost is one read and one write regardless of page size and nothing is re-linked.

    **Utility tags only, and that asymmetry is the design rather than a restriction.** A
    subject tag is content — it says what the page is about — so removing one is a page edit
    and belongs to `write_page`, the same argument that makes `cite_sources` additive. A
    utility tag is machinery: `_UTILITY_TAG_PREFIX` already namespaces it, it is already
    hidden from `orientation_message`'s vocabulary, and it was set by a TOOL rather than
    written by a judgement. Clearing it is that tool's exit. The namespace pays off again —
    the next utility tag is settable and clearable the day it is named, with no code.

    **Both directions, because clearing alone was an asymmetry with no argument behind it.**
    This shipped able only to remove: a client could sign a worklist off and not open one,
    so marking a page to come back to meant a whole-page rewrite — the very cost the clear
    half exists to avoid. The guards differ by direction rather than the tool being two
    tools: the body-marker refusal applies to CLEARING only (dropping the tag is what makes
    a damaged page unlistable; adding one cannot), and the paired `todo:` field is dropped
    on a clear and never written on a set, because its value is a message `--carry` composed
    and this tool cannot invent one.

    **Clearing the tag while the body marker is still there is REFUSED**, because the tag is
    how these pages are found. Drop it with the `**TODO — merged from …**` line still in the
    prose and the page becomes unlistable while still carrying visible damage — strictly
    worse than the state being fixed, and the one outcome this must not produce. The refusal
    names `replace_passage`, which is the call that works (principle 4), and it is what
    `_CARRY_TODO_RE` was compiled for.
    """
    out = {"path": path, "tag": norm_tag(tag), "on": bool(on), "changed": False}
    if not is_utility_tag(tag):
        out["error"] = (
            f"{norm_tag(tag)!r} is not a utility tag. Only tags beginning "
            f"{_UTILITY_TAG_PREFIX!r} are machinery a tool may set and clear; a "
            f"subject tag says what the page is about, so changing one is a page edit — "
            f"use write_page.")
        return out

    p = REPO_ROOT / path
    if not p.is_file():
        out["error"] = f"no page at {path}"
        return out
    why = immutable_page_reason(p)
    if why:
        out["error"] = why
        return out

    content = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^tags:.*$", content, re.MULTILINE)
    tags = parse_tags_line(m.group(0)) if m else []
    out["tags"] = tags
    _has = out["tag"] in tags
    if _has == bool(on):
        out["why"] = (f"the page already carries {out['tag']!r}" if _has
                      else f"the page does not carry {out['tag']!r}")
        return out

    if on:
        # Appended rather than sorted in: `tags:` order is the page's own and a utility tag
        # is not subject matter, so it belongs at the end rather than among the topics.
        new = _set_fm_field(content, "tags", render_tags_line(tags + [out["tag"]]))
        with write_reason("tag"):
            _atomic_write(p, new)
        out["changed"] = True
        out["tags"] = tags + [out["tag"]]
        out["revert"] = f"/wiki/{p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()}/history"
        return out

    marker = _CARRY_TODO_RE.search(content)
    if marker:
        out["error"] = (
            f"{p.name} still carries the carried-summary marker in its body:\n"
            f"  {marker.group(0)}\n"
            f"The tag is how this page is found, so clearing it now would make the page "
            f"unlistable while the damage is still visible in the prose. Fold that material "
            f"into the summary above it and remove the marker line first — "
            f"replace_passage(path={path!r}, old_text=<the marker line and the text under "
            f"it>, new_text=<the rewritten summary>) — then clear the tag.")
        return out

    remaining = [t for t in tags if t != out["tag"]]
    new = _set_fm_field(content, "tags", render_tags_line(remaining))

    # **`--carry` writes TWO markers and clearing one of them is half a fix.** The tag and
    # the `todo:` field are written together by the same block, and this file's own
    # documented way to list these pages is `grep -rl '^todo:'` — so a page signed off by
    # dropping the tag alone stays on that list for ever, which is the same unlistable /
    # still-listed split the body-marker guard above exists to prevent, one field along.
    # Found by asking which OTHER fields have this shape, rather than by a report.
    #
    # **Only the carry marker's own value is removed.** A `todo:` somebody wrote by hand
    # says something this tool cannot read, and deleting a person's note while signing off
    # a tool's is how a metadata edit loses work — so a different value is kept and
    # REPORTED, since the tag clearing is legitimate either way.
    if out["tag"] == _TODO_TAG:
        _m = re.search(r"^todo:[ \t]*(.*)$", content, re.MULTILINE)
        if _m:
            if fm_scalar(_m.group(1)) == _CARRY_TODO_FM:
                new = _drop_fm_field(new, "todo")
                out["todo_cleared"] = _CARRY_TODO_FM
            else:
                out["todo_kept"] = fm_scalar(_m.group(1))
                out["note"] = (
                    f"the todo: field says {out['todo_kept']!r}, which this tool did not "
                    f"write, so it was left — `grep -rl '^todo:'` will still list this "
                    f"page until that work is done and the field removed.")

    with write_reason("tag"):
        _atomic_write(p, new)
    out["changed"] = True
    out["tags"] = remaining
    out["revert"] = f"/wiki/{p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()}/history"
    return out


#: The frontmatter fields `set_page_fields` may write. Every one of them steers the
#: AUTOLINKER or the resolver rather than saying anything about the subject, which is what
#: separates them from `tags:` (content, so a page edit) and from `created:`/`type:`/
#: `raw_source:` (system-managed, and healed from the tree where they drift).
SETTABLE_PAGE_FIELDS = ("aliases", "no_autolink", "deprecated")


def set_page_fields(path: str, *, add_aliases=None, remove_aliases=None,
                    no_autolink=None, deprecated=None) -> dict:
    """Edit a page's `aliases:`, `no_autolink:` or `deprecated:` without rewriting it.

    `set_utility_tag`'s shape and `cite_sources`' argument: the body is never touched,
    only the named frontmatter lines, so the cost is one read and one write whatever the
    page's size and **nothing is re-linked by this call**. A whole-page rewrite of a
    500,000-character page spends ninety seconds in `_autolink` against 22,000 titles,
    which is why the pages most in need of one of these settings were the ones that could
    not have it.

    **These three were the only fields with no exit at all.** Nothing in the server, the
    MCP tools or `agent.py` ever wrote `no_autolink` or `deprecated`, and `aliases` was
    only ever folded IN, additively, by `merge_page` — so every remedy this project
    documents that runs through them was unreachable above the rewrite size:
    `bleeding_titles.py` reports a common-word title whose honest setting is a
    disambiguated title **plus `no_autolink: true`** and cannot apply it, and a bad alias
    produces WRONG links rather than missing ones, which is the worse failure and had to
    be undone by hand.

    **CURATE tier, by the write tier's own test.** That tier is "touches ONE page and is
    revertable from that page's history"; each of these writes is revertable, and none of
    them is confined to one page. An alias enters `_build_title_map`, so from the next
    relink every page in the wiki that writes that name links HERE — the same wiki-wide
    reach that makes `rename_page` a curation tool. `no_autolink` withdraws a page from
    linking everywhere at once, and `deprecated` retires it from `lookup_titles`, which
    then refuses both to update it and to create a replacement.

    **An alias that collides is REFUSED, and that is the guard that matters.** The title
    map is one namespace: an alias equal to another page's title or alias points one name
    at two pages, and since `_build_title_map` is sorted the winner is decided by
    spelling rather than by intent — so every mention of that name would silently link to
    whichever sorted first. A missing alias costs a link; a colliding one moves links off
    a page that was right.
    """
    out = {"path": path, "changed": []}
    p = REPO_ROOT / path
    if not p.is_file():
        out["error"] = f"no page at {path}"
        return out
    why = immutable_page_reason(p)
    if why:
        out["error"] = why
        return out
    content = p.read_text(encoding="utf-8", errors="replace")
    title, aliases, cur_na, cur_dep = _parse_title_fields(content)
    out["title"] = title
    out["aliases"] = list(aliases)
    out["no_autolink"] = cur_na
    out["deprecated"] = cur_dep
    new = content

    add = [str(a).strip() for a in (add_aliases or []) if str(a).strip()]
    drop = [str(a).strip() for a in (remove_aliases or []) if str(a).strip()]
    if add or drop:
        have = {a.lower(): a for a in aliases}
        # The page's own title is not an alias of itself: the exact lookup already finds
        # it, and writing it here would only widen what `_autolink` unlinks as a repeat.
        own = {(title or "").lower()}
        # Every other page's names, to refuse a collision. Built from the title map so
        # this asks exactly the question `_build_title_map` will ask.
        try:
            _rel_self = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
        except ValueError:
            out["error"] = f"{path} is outside the wiki"
            return out
        taken = {}
        for _t, _r in _build_title_map():
            if _r != _rel_self:
                taken.setdefault(_t.lower(), _r)
        clash = [(a, taken[a.lower()]) for a in add if a.lower() in taken]
        if clash:
            out["error"] = (
                "refused — " + "; ".join(
                    f"{a!r} is already a title or alias of wiki/{r}" for a, r in clash) +
                ". The title map is one namespace, so an alias pointing a name at two "
                "pages makes the winner a matter of spelling: every mention of it would "
                "link to whichever sorts first, silently. If those pages are the same "
                "subject, merge_pages them; if they are different, the alias belongs to "
                "neither and the name needs writing out in full.")
            return out
        self_named = [a for a in add if a.lower() in own]
        if self_named:
            out["aliases_skipped"] = self_named
            out["note"] = ("an alias equal to the page's own title was skipped: the exact "
                           "lookup already finds it, and it would only add a second name "
                           "for the autolinker to spend a section's one mention on.")
        kept = [a for a in aliases if a.lower() not in {d.lower() for d in drop}]
        out["aliases_removed"] = [a for a in aliases if a not in kept]
        merged = kept + [a for a in add
                         if a.lower() not in have and a.lower() not in own
                         and a.lower() not in {x.lower() for x in kept}]
        if merged != aliases:
            import json as _json
            if merged:
                line = "aliases: " + _json.dumps(merged, ensure_ascii=False)
                new = (_set_fm_field(new, "aliases", line)
                       if re.search(r"^aliases:", new, re.MULTILINE) else
                       re.sub(r"^(title:[^\n]*\n)", r"\1" + line + "\n", new, count=1,
                              flags=re.MULTILINE))
            else:
                # An empty list would sit in the frontmatter saying nothing; the absent
                # field and `aliases: []` mean the same to every reader of it.
                new = _drop_fm_field(new, "aliases")
            out["changed"].append("aliases")
            out["aliases"] = merged

    for _field, _want, _cur in (("no_autolink", no_autolink, cur_na),
                                ("deprecated", deprecated, cur_dep)):
        if _want is None or bool(_want) == _cur:
            continue
        if _want:
            new = _set_fm_field(new, _field, f"{_field}: true")
        else:
            # Removed rather than written `false`, for `aliases: []`'s reason: every
            # reader of these two treats an absent field and a false one alike.
            new = _drop_fm_field(new, _field)
        out["changed"].append(_field)
        out[_field] = bool(_want)

    if not out["changed"]:
        out["why"] = "nothing to change — the page already says this"
        return out
    with write_reason("fields"):
        _atomic_write(p, new)
    out["revert"] = f"/wiki/{p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()}/history"
    if "aliases" in out["changed"] or "no_autolink" in out["changed"]:
        out["relink"] = ("the title map is rebuilt from this, but pages written BEFORE it "
                         "keep the links they have until the next write to them or a "
                         "whole-wiki relink.")
    return out


def _carry_todo_line(loser_rel: str) -> str:
    """The visible marker a carried summary gets.

    Visible on purpose. The frontmatter `todo:` makes the page findable by a tool; this
    makes it obvious to anyone reading the page that the summary is a pile awaiting a
    rewrite rather than something somebody wrote. Both halves are needed — a marker only
    a grep can see is a marker nobody acts on, and a marker only a reader can see cannot
    be listed.
    """
    return f"**TODO \u2014 merged from {Path(loser_rel).name}, fold into the summary above:**"


def _carry_block(lines: "list[str]") -> str:
    """Carried lines joined the way their own markup requires.

    `"\\n\\n".join` looked obviously right and broke every list it touched. A
    `## Contradictions` section is `- **Claim**: ...` followed by its `Status:` line, and a
    blank line between them makes three one-item lists out of one structure and orphans
    each status from the claim it belongs to. Observed on a live merge of two Iran-war
    pages, in the first hour the flag existed.

    Consecutive list items are joined with a single newline; a paragraph gets a blank line
    before it, because two paragraphs run together are one paragraph.
    """
    out, in_list = "", False
    for line in lines:
        is_item = bool(re.match(r"^\s*[-*+]\s", line))
        # A continuation of the item above: markdown's own rule, an indented line, plus the
        # schema's unindented `Status:` form, which `## Contradictions` is full of.
        is_cont = bool(re.match(r"^(?:\s+\S|\w[^:\n]{0,40}:\s)", line))
        if not out:
            out, in_list = line, is_item
            continue
        # One newline keeps a list a list: an item joining a list already open, or a
        # continuation line joining the item it belongs to. Everything else is a new
        # paragraph, and two paragraphs run together are one paragraph.
        tight = (is_item and in_list) or (is_cont and in_list)
        out += ("\n" if tight else "\n\n") + line
        in_list = is_item or (in_list and is_cont)
    return out


def _survivor_summary(surv_text: str) -> "tuple[str, str]":
    """The survivor's own summary section, and the call that writes it.

    **Naming the LOSER's section here was a principle-4 bug of the documented worst kind.**
    Merging two `concepts/` pages into an `entities/` one, the refusal said
    `update_section(section='Definition')` -- the losers' heading -- so following it either
    gets refused for a section that does not exist or, through `append_section`, puts a
    `## Definition` onto an entity page. A refusal that renames one violation into another
    is exactly what principle 4 exists to stop, and this one was reported from a live run
    on `us-iran-war.md` within a day of the flag shipping.

    The survivor's own heading wins where it has one, so a page calling its summary
    something unusual is not told to grow a second one. Otherwise the type's template
    opener (`_OPENER`), with `append_section` rather than `update_section`, because the
    section is not there to update.
    """
    for want in _SUMMARY_SECTIONS:
        found = _find_section(surv_text, want)
        if found:
            return found[0].lstrip("# ").strip(), "update_section"
    t_m = re.search(r"^type:\s*(\S+)", surv_text, re.MULTILINE)
    return _OPENER.get(t_m.group(1).strip() if t_m else "", "Overview"), "append_section"


def _carry_lines(surv_text: str, groups: dict) -> "tuple[str, list]":
    """Append each group of carried lines to the survivor's matching section.

    Appending is legitimate HERE and nowhere near a summary, which is why the caller
    filters those out before this is reached. A merge is a consolidation the operator has
    already decided on, and these lines are by construction things the survivor does not
    say — so this is the one place in the codebase where adding prose to a section is the
    correct move rather than the accretion the write guards refuse.

    A section the survivor lacks is created at the end of the body, before the generated
    `## Sources`, which `_inject_sources_section` rewrites on the next write anyway — and
    its name is RETURNED, so the caller can report it.

    **Reporting it is the honest limit of this whole feature.** The two pages name the
    same section differently ("Positions" against "Political Stances") more often than
    they agree, and deciding those two headings are one subject is a judgement, not a
    string comparison. A version of this claimed it mapped them and did not. So a
    differently-named section is created, exactly as `append_section` creates one when
    asked for a template heading a page calls something else, and reported for the same
    reason: creating a section is legitimate, a refusal would have no escape hatch, and
    the operator is the only one who can tell whether the two should be one.
    """
    body_start = 0
    m = re.match(r"^---\s*\n.*?\n---\s*\n", surv_text, flags=re.DOTALL)
    if m:
        body_start = m.end()
    head, body = surv_text[:body_start], surv_text[body_start:]
    made = []

    for section, lines in groups.items():
        block = _carry_block(lines)
        dest = _carry_destination(body, section)
        if dest:
            found = _find_section(body, dest)
            if found:
                _h, start, end = found
                existing = body[start:end].rstrip()
                body = body[:start] + existing + "\n\n" + block + "\n\n" + body[end:]
                continue
        # No such section on the survivor: make one, ahead of ## Sources.
        src = re.search(r"^#{1,6}[ \t]*Sources[ \t]*$", body, re.MULTILINE)
        new = f"## {section}\n\n{block}\n\n"
        body = (body[:src.start()] + new + body[src.start():]) if src \
            else body.rstrip() + "\n\n" + new
        made.append(section)
    return head + body, made


def _merge_page_impl(loser_rel: str, survivor_rel: str, extra_aliases=(),
               force: bool = False, dry_run: bool = False, carry: bool = False,
               strict_summary: bool = False) -> dict:
    """Fold one page into another: repoint every link, carry the names and sources over,
    then delete the loser.

    find_duplicate_pages.py finds these — one subject under two slugs, "GDP" and "Gross
    Domestic Product" — and is report-only because deciding they are the same thing needs
    judgment. Once you have decided, everything that follows is mechanical, and doing it by
    hand means finding every link by grep and getting the relative paths right from each
    referring directory.

    **The body is not merged here.** Combining two pages' prose is the judgment half, and a
    tool that concatenated them would produce exactly the duplication the wiki is trying to
    avoid. So this refuses while the loser still says anything the survivor does not, and
    prints those lines: move them yourself (the page's Edit button, or ask the agent to,
    now that section 6b exists), then run this again. --force skips the check for when you
    have deliberately decided the remainder is redundant.

    What it does carry over, because losing it would be silent damage:
      - every link that pointed at the loser, repointed and re-relativized per page
      - the loser's sources:, unioned into the survivor's — provenance outlives the page
      - the loser's title and aliases, added as aliases of the survivor, so prose that
        said "GDP" still resolves after the page called GDP is gone

    The loser's version history under wiki/.history/ is deliberately left in place: it is
    the only remaining copy of what the page said, and nothing else references it.
    """
    result = {"repointed": [], "aliases": [], "sources_added": [], "outstanding": [],
              "outstanding_detail": [], "carried": {}, "new_sections": [],
              "todo": None, "todo_tag": None,
              "deleted": None, "error": None}
    loser = (WIKI_DIR / loser_rel) if not str(loser_rel).startswith("wiki/") else REPO_ROOT / loser_rel
    surv = (WIKI_DIR / survivor_rel) if not str(survivor_rel).startswith("wiki/") else REPO_ROOT / survivor_rel

    for p_, label in ((loser, "page to merge"), (surv, "surviving page")):
        try:
            p_.resolve().relative_to(WIKI_DIR.resolve())
        except ValueError:
            result["error"] = f"{label} is not inside wiki/: {p_}"
            return result
        if not p_.exists():
            result["error"] = f"{label} does not exist: {p_}"
            return result
        if p_.name == "index.md" or p_.resolve() == (WIKI_DIR / "log.md").resolve():
            result["error"] = f"{p_.name} is managed automatically and cannot be merged"
            return result
    if loser.resolve() == surv.resolve():
        result["error"] = "a page cannot be merged into itself"
        return result
    if loser.parent.name == "sources" or surv.parent.name == "sources":
        result["error"] = ("wiki/sources/ pages are immutable — they record one source "
                           "each and are never merged")
        return result

    l_text, s_text = (x.read_text(encoding="utf-8", errors="replace") for x in (loser, surv))
    s_on_disk = s_text          # --carry rewrites s_text, so the write below needs the
                                # version actually on disk to compare against. Comparing
                                # with the carried text instead means a merge whose only
                                # change is the carry is computed and never written.
    l_title = _fm_title(l_text) or loser.stem
    s_title = _fm_title(s_text) or surv.stem

    # Every name either page has for the subject, longest first so the fullest form wins.
    # Both pages describe the SAME subject — that is the judgement the caller already made
    # by running this — so a sentence that differs only in which name it uses is not a
    # different sentence. Without this, merging "New York University Langone Health" into
    # "NYU Langone Health" was refused because "<long name> is an academic medical center"
    # does not contain "<short name> is an academic medical center", and the refusal then
    # blocked the very cleanup the naming mismatch had made necessary.
    _l_t, _l_al, _na2, _dep2 = _parse_title_fields(l_text)
    _s_t, _s_al, _na, _dep = _parse_title_fields(s_text)
    _subject_names = sorted(
        {n.lower() for n in ([l_title, s_title] + list(_l_al) + list(_s_al)) if n},
        key=len, reverse=True)
    # Word-bounded, not length-limited. A short alias like "NY" or "US" is a real name and
    # should fold; what must never happen is folding it inside "company" or "USA". A length
    # cutoff looked like the guard for that and is not one — the fold runs over BOTH pages,
    # so mangling is symmetric and cancels out, which is exactly why no test could catch
    # the cutoff being removed.
    _subject_re = (re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in _subject_names)
                              + r")(?!\w)")
                   if _subject_names else None)

    # What does the loser still say that the survivor does not? Compared line by line with
    # links flattened, the subject's names folded together and whitespace normalized,
    # ignoring headings and the generated Sources section — the same shape of test
    # find_duplicate_sections uses to decide when a merge needs no judgment.
    # Each claim carries the section it came from and the line as written, which is what
    # makes --carry possible: moving a delta by hand was the one manual step left in a
    # merge, and the information needed to place it was already being computed here and
    # thrown away. The normalized form is still what gets COMPARED, and `outstanding`
    # still holds those normalized strings, because that is what callers already read.
    def _claims(text):
        body = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
        body = re.split(r"^#{1,6}[ \t]*Sources[ \t]*$", body, flags=re.MULTILINE)[0]
        out, section = [], ""
        for raw in body.splitlines():
            hm = re.match(r"^(#{2,6})[ \t]*(\S.*?)[ \t]*$", raw)
            if hm:
                section = hm.group(2).strip()
                continue
            line = _MD_LINK_RE.sub(r"\1", raw).strip().lstrip("-*• ").strip()
            if len(line) > 25 and not line.startswith("#"):
                norm = " ".join(line.split()).lower()
                if _subject_re:
                    norm = _subject_re.sub("\u00absubject\u00bb", norm)
                # rstrip, not strip: leading whitespace is what makes an indented
                # `Status:` line a continuation of the `- **Claim**:` above it, and
                # stripping it orphaned every one of them on carry.
                out.append({"norm": norm, "raw": raw.rstrip(), "section": section})
        return out

    s_claims = [c["norm"] for c in _claims(s_text)]

    def _fold(text):
        """One sentence reduced to the same form `_claims` reduces a line to.

        The `lstrip` is load-bearing and was missing: `_claims` strips a line's list marker
        before comparing, so a survivor bullet is stored as bare prose — while a loser
        sentence kept its `- `, never matched, and the bullet was carried whole. Every list
        item whose first sentence the survivor already had was duplicated on merge.
        """
        n = _MD_LINK_RE.sub(r"\1", text).strip().lstrip("-*\u2022 ").strip()
        n = " ".join(n.split()).lower()
        return _subject_re.sub("\u00absubject\u00bb", n) if _subject_re else n

    # **A claim is compared SENTENCE by sentence, not line by line, and that is a data-loss
    # fix rather than a convenience.** A claim is a line, a section's prose is one line per
    # paragraph, and the old test asked whether either line contained the other — so a
    # loser paragraph that REPEATED the survivor's and then added a sentence satisfied
    # `survivor_line in loser_line`, counted as already said, and the merge went through
    # and deleted it. Silently, with no --force and nothing in the output: the one shape
    # where a page genuinely extends another is the one shape that was dropped. Found by a
    # test written for the reporting, which is the only reason it was found at all.
    #
    # The same split gives the reporting what it needed anyway. `new` is the sentences the
    # survivor does not say, so an operator is handed the delta instead of the paragraph
    # holding it — "editing deltas by hand is a real pain", which is what started this.
    # `norm` stays the whole line, because that is what callers already read.
    detail = []
    for c in _claims(l_text):
        fresh = [sent.strip() for sent in _sentences(c["raw"])
                 if len(_fold(sent)) > 25
                 and not any(_fold(sent) in sc for sc in s_claims)]
        # A line the splitter cannot divide is judged whole, with the old symmetric test:
        # a one-sentence paragraph reflowed or re-punctuated is not new material, and
        # treating it as such would make every merge refuse.
        all_sents = [x for x in _sentences(c["raw"]) if len(_fold(x)) > 25]
        if not fresh:
            if any(c["norm"] in sc or sc in c["norm"] for sc in s_claims):
                continue
            fresh = [c["raw"]]
        c["summary"] = _norm_heading(c["section"]) in _SUMMARY_SECTIONS
        if len(fresh) == len(all_sents) and all_sents:
            # Nothing was dropped, so the line is carried VERBATIM. Rebuilding it from
            # stripped sentences loses the leading whitespace and the list marker, and a
            # `  Status:` line without its two spaces is no longer a continuation of the
            # `- **Claim**:` above it — which is how the carried Contradictions list came
            # out flat on the live run.
            c["new"] = c["raw"]
        else:
            # A partial carry keeps the line's own prefix, for the same reason.
            pre = re.match(r"^\s*(?:[-*+]\s+)?", c["raw"]).group(0)
            c["new"] = pre + " ".join(fresh)
        detail.append(c)
    result["outstanding"] = [c["norm"] for c in detail]
    result["outstanding_detail"] = detail

    if detail and carry and not force:
        # Everything but the summary is placed mechanically. A summary delta is NOT, on
        # purpose: appending a sentence to an `## Overview` is precisely the accretion
        # `_accreted_dated_sentences` refuses, and a tool that did it under the banner of
        # making merges easier would be manufacturing the wiki's worst existing defect one
        # merge at a time. Those sentences are handed back with the call that resolves
        # them, and they are usually one or two — so this turns "move every delta by hand"
        # into "rewrite one paragraph", which is the judgement half and nothing else.
        # **The summary is carried too, under a TODO marker.** It is NOT appended blind:
        # asked for this directly — *"could you just carry into the overview / definition
        # so I don't have to do this one at a time. Mark the page with TODO or something,
        # but just do it?"* — after the strict version turned a 28-group cleanup into 28
        # separate summary rewrites, each one blocking the merge behind it.
        #
        # The objection it overrides was real and the answer is the marker. What
        # `_accreted_dated_sentences` refuses is a summary growing by a sentence per
        # ingest with **nothing recording that it happened**, so the page reads as though
        # someone wrote it that way and only `overview_drift.py` ever notices. A carried
        # summary is marked in the body AND flagged in frontmatter, so it is a declared,
        # listable, temporary state. That is a different thing from silent accretion, and
        # `--strict-summary` keeps the old refusal for anyone who wants it.
        groups, summary_carried = {}, False
        for c in detail:
            dest = c["section"] or "Background"
            if c["summary"]:
                if strict_summary:
                    continue
                dest = _survivor_summary(s_text)[0]
                if not summary_carried:
                    groups.setdefault(dest, []).append(_carry_todo_line(loser_rel))
                    summary_carried = True
            groups.setdefault(dest, []).append(c["new"])
        if groups:
            carried, made = _carry_lines(s_text, groups)
            result["new_sections"] = made
            if carried != s_text:
                result["carried"] = {k: list(v) for k, v in groups.items()}
                # Written HERE rather than left to the write below, because a summary
                # delta refuses the merge and returns before that point — so the lines
                # this just placed were reported as carried and then silently dropped.
                # Found by running the real CLI end to end on an AIPAC-shaped fixture;
                # every unit test passed throughout.
                s_text = carried
                if not dry_run:
                    _atomic_write(surv, s_text)
                    s_on_disk = s_text
        if summary_carried:
            result["todo"] = _CARRY_TODO_FM
            if not re.search(r"^todo:", s_text, re.MULTILINE):
                s_text = _set_fm_field(s_text, "todo",
                                       f"todo: {fm_quote(_CARRY_TODO_FM)}")
            # And a real `_todo` TAG, so the tag pages that already exist find them:
            # *"add a Tag 'todo' for todo items, so I can dig them out quickly"*. The
            # frontmatter field says WHY; the tag is the index. Through
            # `parse_tags_line`/`render_tags_line` like every other tag writer, or this
            # becomes the fifth place that disagrees about what a tag is.
            _tag_m = re.search(r"^tags:[^\n]*$", s_text, re.MULTILINE)
            _tags = parse_tags_line(_tag_m.group(0)) if _tag_m else []
            if _TODO_TAG not in _tags:
                _tags.append(_TODO_TAG)
                s_text = _set_fm_field(s_text, "tags", render_tags_line(_tags))
                result["todo_tag"] = _TODO_TAG
            if not dry_run:
                _atomic_write(surv, s_text)
                s_on_disk = s_text
        left = [c for c in detail if c["summary"] and strict_summary]
        result["outstanding"] = [c["norm"] for c in left]
        result["outstanding_detail"] = left
        detail = left

    if detail and not force:
        if carry:
            sec, verb = _survivor_summary(s_text)
            lsec = detail[0]["section"] or "its summary"
            result["error"] = (
                f"{len(detail)} line(s) of {loser_rel}'s ## {lsec} are not on "
                f"{survivor_rel}, and a summary is rewritten, never appended to — "
                f"appending there is the accretion the write guards refuse. Rewrite it to "
                f"account for them:\n"
                f"  {verb}(path='{survivor_rel}', section='{sec}', "
                f"content=<one summary covering both>)\n"
                f"Then run this again. Everything outside the summary has already been "
                f"carried over. --force if you have read these and decided they add "
                f"nothing.")
        else:
            result["error"] = (
                f"{loser_rel} still says {len(detail)} thing(s) {survivor_rel} does not. "
                f"Move them first — merging bodies is the part that needs judgment, and "
                f"concatenating them would just recreate the duplication. --carry places "
                f"every non-summary line under its own section on the survivor; --force "
                f"skips the check once you have decided the remainder is redundant.")
        return result

    # --- carry the names over -----------------------------------------------------
    s_aliases, l_aliases = _s_al, _l_al
    have = {a.lower() for a in s_aliases} | {s_title.lower()}
    add = [a for a in ([l_title] + list(l_aliases) + list(extra_aliases))
           if a and a.lower() not in have and not have.add(a.lower())]
    new_s = s_text
    if add:
        result["aliases"] = add
        merged = list(s_aliases) + add
        import json as _json
        line = "aliases: " + _json.dumps(merged, ensure_ascii=False)
        new_s = (_set_fm_field(new_s, "aliases", line) if re.search(
            r"^aliases:", new_s, re.MULTILINE) else
            re.sub(r"^(title:[^\n]*\n)", r"\1" + line + "\n", new_s, count=1, flags=re.MULTILINE))

    # --- carry provenance over ----------------------------------------------------
    def _sources_of(text):
        m = re.search(r"^sources:\s*\[(.*?)\]", text, re.MULTILINE | re.DOTALL)
        return [x for x in re.findall(r'"([^"]+)"', m.group(1) if m else "") if x.strip()]
    s_src, l_src = _sources_of(new_s), _sources_of(l_text)
    extra_src = [x for x in l_src if x not in s_src]
    if extra_src:
        result["sources_added"] = extra_src
        joined = ", ".join(f'"{x}"' for x in s_src + extra_src)
        new_s = _set_fm_field(new_s, "sources", f"sources: [{joined}]")

    if not dry_run and new_s != s_on_disk:
        _atomic_write(surv, new_s)

    # --- repoint every link that pointed at the loser -----------------------------
    import os as _os
    # Hoisted: both were re-evaluated inside the per-link callback below, so `.resolve()`
    # cost a syscall for every markdown link on every page in the wiki.
    _loser_resolved = loser.resolve()
    _surv_resolved = surv.resolve()
    # A link can only resolve to the loser if its final path component IS the loser's
    # filename — `.resolve()` of `a/b/../c.md` still ends in `c.md` — so a page whose text
    # does not contain that name cannot possibly link to it. The same `basename not in`
    # prefilter the autolinker's group 1 already carries, for the same reason: without it
    # this loop reads every page in the wiki and then runs a regex with two filesystem
    # resolves per link over all of it. Measured on a 3,002-page fixture with 75,020 links:
    # 162,056 realpath() calls and 2.61s to repoint 20 pages, 0.67% of the wiki.
    # Lowered on both sides because being wrong here leaves a DANGLING link to a deleted
    # page; one lowered copy per page is far cheaper than the regex and syscalls it skips.
    _loser_name = loser.name.lower()
    for f in wiki_pages():
        if f.resolve() == _loser_resolved or is_generated_page(f):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _loser_name not in text.lower():
            continue

        # **The SURVIVOR's own link to the loser is stripped, never repointed.** Repointing
        # it produced a link from the survivor to itself — reported from a live cleanup and
        # found on two pages. Skipping it instead would be worse: the loser is about to be
        # deleted, so the link would simply dangle. Plain text is the only answer that is
        # right afterwards, and it is the one `rename_page` already gives a link whose
        # display text the rename has made wrong.
        _is_survivor = f.resolve() == _surv_resolved

        def _fix(m, _page=f, _self=_is_survivor):
            target = m.group(2).split("#", 1)[0]
            if not target or target.startswith(("http", "#", "mailto")):
                return m.group(0)
            try:
                if (_page.parent / target).resolve() != _loser_resolved:
                    return m.group(0)
            except OSError:
                return m.group(0)
            if _self:
                result["self_links_stripped"] = (
                    result.get("self_links_stripped", 0) + 1)
                return m.group(1)
            rel = _os.path.relpath(surv, _page.parent)
            return f"[{m.group(1)}]({rel})"

        fixed = _MD_LINK_RE.sub(_fix, text)
        if fixed != text:
            result["repointed"].append(f.relative_to(WIKI_DIR).as_posix())
            if not dry_run:
                _atomic_write(f, fixed)

    result["deleted"] = loser.relative_to(WIKI_DIR).as_posix()
    if not dry_run:
        # **Snapshot the loser before destroying it — a merge was the one operation here
        # that could not be undone.** The merge writes the SURVIVOR and never writes the
        # loser, so this `unlink` walked straight past `_atomic_write` and therefore past
        # `_snapshot_version`, whose own docstring calls itself "the backstop that makes
        # [data loss] recoverable regardless of whether the guard that should have caught
        # them works". What `wiki/.history/<loser>/` held was the content from before the
        # loser's LAST write, not its final state, so a merge that carried the wrong lines
        # — the exact failure `_claims` and `--carry` have each been repaired for — lost
        # the difference permanently.
        #
        # One call closes it: the final content lands in the loser's own history, stamped
        # `merge`, so `/wiki/<loser>/history` still answers for a page that no longer
        # exists and the text can be read back by hand. The page is still gone; what
        # changes is that what it SAID is not.
        with write_reason("merge"):
            _snapshot_version(loser, "")
        loser.unlink()
        _title_map_cache_reset()
    return result


def _title_map_cache_reset() -> None:
    """Drop the title map after a page is deleted. _atomic_write invalidates on writes;
    an unlink is the one mutation it never sees."""
    global _title_map_cache
    _title_map_cache = None


#: The `match` values `duplicate_page_groups` emits, in report order. One tuple rather
#: than string literals in the function and a second copy in serve.py's filter: a rule
#: added below has to become a value that route accepts, and two lists is how it would
#: instead become a value that route rejects.
DUPLICATE_MATCH_KINDS = ("exact", "plural")


def duplicate_page_groups() -> "list[dict]":
    """Pages that probably describe one subject under different titles.

    The exact-match lookup that decided create-vs-update saw "Pacific Gas and Electric
    Company", "Pacific Gas & Electric Co." and "Pacific Gas & Electric" as three unrelated
    names, so each got a page. `lookup_titles` reports these as SIMILAR at ingest time now,
    which stops new ones and does nothing about the pages already split.

    **Report-only, and the judgement it cannot have is the whole reason.** A parent holding
    company and its operating subsidiary normalise to the same key ("PG&E Corporation" and
    "PG&E") and are correctly TWO pages, while five spellings of one utility are correctly
    one. So this answers "these collide", never "merge these".

    Moved out of `tools/find_duplicate_pages.py` — 54 lines of top-level script, the same
    unreachable shape `rename_page.py` had — so a route, a test and the CLI share one
    answer about what a collision is. Source pages are excluded by design: they are
    one-per-ingest and share wording constantly, so every ingest would look like a
    duplicate.

    Every group carries `match`: `exact` for the normalized-title collision above, and
    `plural` for the weaker singular/plural fold (`_singular_title_key`). They are
    reported apart, and exact first, because a report that cannot say which rule found a
    pair makes its strong findings read like its guesses.
    """
    groups: dict = {}
    for p in wiki_pages():
        rel = p.relative_to(WIKI_DIR)
        if (rel.parts and rel.parts[0] == "sources") or is_generated_page(p):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        title = _fm_title(text)
        if not title:
            continue
        key = _norm_title_key(title)
        if key:
            groups.setdefault(key, []).append(
                {"title": title, "path": f"wiki/{rel.as_posix()}", "chars": len(text)})
    out = [{"key": k, "match": "exact", "pages": v}
           for k, v in groups.items() if len(v) > 1]

    # **Singular/plural pairs are invisible to the key above**, which lowercases, strips
    # parentheticals and legal suffixes and rejoins acronyms, and does no stemming at all
    # — so "Tariff" and "Tariffs" are two unrelated strings and nothing ever reported
    # them. Asked for after a cleanup pass could not find any of them and concluded the
    # software could not list pages; the enumeration was never the gap, the matching rule
    # was.
    #
    # A second pass over the KEYS rather than the pages, so the expensive half — reading
    # every page — is still done once. A group is reported only when the fold brings
    # together titles the exact key had kept apart (`len(keys) > 1`), so a set of
    # spellings that already collided produces no second entry.
    #
    # Where both apply the two groups DO overlap, and that is deliberate: "Tariff" and
    # "The Tariff" collide exactly, "Tariffs" folds onto them, and the plural group lists
    # all three because the decision in front of the reader is which of the three
    # survives. They carry the same `key` and are told apart by `match` — a plural group
    # listing only the odd one out would make the reader assemble that view by hand.
    by_singular: dict = {}
    for k in groups:
        by_singular.setdefault(_singular_title_key(k), []).append(k)
    for singular, keys in by_singular.items():
        if len(keys) < 2:
            continue
        out.append({"key": singular, "match": "plural",
                    "pages": [pg for k in sorted(keys) for pg in groups[k]]})

    # Exact collisions first, then the weaker plural ones; biggest group first within each,
    # since the page with five spellings is the one worth starting on, and a tiebreak on
    # the key keeps two runs comparable. Ordering by confidence matters here: a reader who
    # meets a doubtful plural pair at the top trusts the whole report less.
    out.sort(key=lambda g: (g["match"] != "exact", -len(g["pages"]), g["key"]))
    return out


_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

#: The directory decides a page's `type:`. See `rename_page`'s note on the half-move.
_RENAME_DIR_TYPE = {"entities": "entity", "concepts": "concept", "synthesis": "synthesis"}


def rename_page(old_rel: str, new_rel: str, new_title: "str | None" = None,
                dry_run: bool = False) -> dict:
    """Rename a page — the file, its history, its `title:`, and every link pointing at it.

    **Moved here out of `tools/rename_page.py`, which was 205 lines of top-level script
    with no functions at all.** CLAUDE.md already recorded why that mattered: *"the one
    maintenance tool whose logic is not in `agent.py`, so nothing in-process can reach it —
    which is exactly how its copy of the generated-pages bug went uncovered while
    `merge_page`'s was caught. Worth moving into `agent.py` like the others."* Exposing it
    over HTTP is the forcing function; the logic is identical, and the script is now a
    thin CLI over this, so its behaviour is unit-testable in-process for the first time.

    Errors are RETURNED rather than `sys.exit`ed, because two callers need them: the CLI
    prints and exits non-zero, a route answers 400. A tool that can only die is a tool only
    a terminal can use.

    Three behaviours worth keeping in view, each of which cost something to learn:

    - **A link whose display text was the OLD title is stripped to plain text, not
      repointed.** That text is what the rename declares wrong: the page titled "United"
      turned "United Nations" into "[United](…) Nations" across the wiki, so repointing it
      would relabel a country's name as an airline. `relink.py` afterwards re-links the
      prose that genuinely names the subject and leaves the prose that never meant it.
    - **A move between directories carries `type:` with it.** The script moved
      `concepts/ebola.md` to `entities/ebola.md` and left `type: concept` behind, which is
      worse than the misfile it was correcting — `_OPENER`, `section_inventory.py` and
      `bleeding_titles.py` all read the FIELD. The directory is the unambiguous signal, so
      it wins.
    - **`index.md` is rebuilt, never repointed**, and `log.md` is skipped entirely. Both
      are `_GENERATED_PAGES`: patching the index is undone by the next rebuild, and
      repointing a link in the log rewrites what the log says happened.
    """
    out = {"ok": False, "old": old_rel, "new": new_rel, "old_title": "", "new_title": "",
           "type_changed": None, "repointed": 0, "stripped": 0, "pages_touched": 0,
           "history_moved": False, "notes": [], "dry_run": bool(dry_run)}

    wiki = WIKI_DIR.resolve()
    try:
        src = (REPO_ROOT / old_rel).resolve() if not Path(old_rel).is_absolute() \
            else Path(old_rel).resolve()
        dst = (REPO_ROOT / new_rel).resolve() if not Path(new_rel).is_absolute() \
            else Path(new_rel).resolve()
    except OSError as e:
        out["error"] = f"bad path: {e}"
        return out
    for p, label in ((src, "source"), (dst, "destination")):
        try:
            p.relative_to(wiki)
        except ValueError:
            out["error"] = f"{label} must be inside wiki/: {p}"
            return out
    if not src.is_file():
        out["error"] = f"not found: {old_rel}"
        return out
    if dst.exists():
        out["error"] = f"destination already exists: {new_rel}"
        return out
    if not _SLUG_RE.fullmatch(dst.stem):
        # Name the call that works, not the rule that was broken (principle 4). The
        # correction is mechanical, so there is no reason to make the caller guess it.
        fix = re.sub(r"[^a-z0-9]+", "-", dst.stem.lower()).strip("-")
        hint = ""
        if fix and _SLUG_RE.fullmatch(fix):
            out["suggested_path"] = (
                f"{PurePosixPath(new_rel).parent.as_posix()}/{fix}.md")
            hint = f" Did you mean {out['suggested_path']} ?"
        out["error"] = (f"destination filename is not a valid slug: {dst.name}. Page files "
                        f"are lowercase-hyphenated — letters, digits and single hyphens "
                        f"only.{hint}")
        return out
    why = immutable_page_reason(src)
    if why:
        out["error"] = why
        return out

    text = src.read_text(encoding="utf-8", errors="replace")
    old_title = _fm_title(text) or src.stem
    out["old_title"] = old_title
    out["new_title"] = new_title or old_title
    new_text = text
    if new_title:
        new_text = re.sub(r"^title:.*$", f"title: {fm_quote(new_title)}", new_text,
                          count=1, flags=re.MULTILINE)
        # The H1 normally repeats the title; keep them in step.
        new_text = re.sub(r"^#\s+" + re.escape(old_title) + r"\s*$", f"# {new_title}",
                          new_text, count=1, flags=re.MULTILINE)

    old_wrel = src.relative_to(wiki)
    new_wrel = dst.relative_to(wiki)
    old_dir = old_wrel.parts[0] if old_wrel.parts[:-1] else ""
    new_dir = new_wrel.parts[0] if new_wrel.parts[:-1] else ""
    want_type = _RENAME_DIR_TYPE.get(new_dir)
    if want_type and old_dir != new_dir:
        tm = re.search(r"^type:[ \t]*(\S+)[ \t]*$", new_text, re.MULTILINE)
        if tm and tm.group(1) != want_type:
            out["type_changed"] = (tm.group(1), want_type)
            new_text = re.sub(r"^type:[ \t]*\S+[ \t]*$", f"type: {want_type}",
                              new_text, count=1, flags=re.MULTILINE)
            opener = _OPENER.get(want_type)
            wrong = {"entity": "Definition", "concept": "Overview"}.get(want_type)
            if opener and wrong and re.search(r"^#{2,6}[ \t]*" + wrong + r"[ \t]*$",
                                              new_text, re.MULTILINE):
                out["notes"].append(
                    f"the page still opens with '## {wrong}'; a {want_type} page wants "
                    f"'## {opener}'. rename_section.py, or fix it in the editor.")

    # **The renamed page's OWN links were never looked at, and a self-link therefore
    # survived the move pointing at a filename that no longer existed.** The loop below
    # skips `src` deliberately — its content is being rewritten here and written to `dst`,
    # so repointing it in place would be undone — but "skip it" silently included its
    # links. Reported from a live cleanup, where a merge had left the self-link and the
    # rename then broke it; `repointed: 0` was the symptom, and it reads as "there was
    # nothing to do".
    #
    # Resolved against `src`, which is where the page still is: a link written relative to
    # the old location is what has to be recognised. A self-link survives as a bare
    # fragment or as plain text, so the new path never enters into it — which is what
    # stops the next rename breaking it again.
    new_text, _self_stripped, _self_frag = strip_self_links(src, new_text)
    if _self_stripped or _self_frag:
        out["self_links_stripped"] = _self_stripped
        out["self_links_refragmented"] = _self_frag
        out["notes"].append(
            f"this page linked to itself {_self_stripped + _self_frag} time(s) — a merge "
            f"is the usual cause. Removed: a link to the page you are on goes nowhere, "
            f"and it breaks on a rename like this one."
            + (f" {_self_frag} kept as a bare #fragment." if _self_frag else ""))

    edits = []
    # Same `basename not in` prefilter as merge_page's repoint loop, for the same reason:
    # a link can only resolve to `src` if its final path component IS src's filename, so a
    # page not containing that name cannot link to it. Without it this reads every page in
    # the wiki and runs a regex with a filesystem resolve per link over all of it.
    _src_name = src.name.lower()
    for page in wiki_pages():
        if page.resolve() == src or is_generated_page(page):
            continue
        body = page.read_text(encoding="utf-8", errors="replace")
        if _src_name not in body.lower():
            continue
        prefix = "../" * len(page.parent.relative_to(WIKI_DIR).parts)

        def _fix(m, _page=page, _prefix=prefix):
            label, target = m.group(1), m.group(2)
            if target.startswith(("http", "#", "mailto")):
                return m.group(0)
            try:
                if (_page.parent / target).resolve() != src:
                    return m.group(0)
            except OSError:
                return m.group(0)
            if new_title and label.strip().lower() == old_title.lower():
                out["stripped"] += 1
                return label
            out["repointed"] += 1
            return f"[{label}]({_prefix}{new_wrel.as_posix()})"

        fixed = _MD_LINK_RE.sub(_fix, body)
        if fixed != body:
            out["pages_touched"] += 1
            edits.append((page, fixed))

    if dry_run:
        out["ok"] = True
        return out

    begin_write_scope()
    with write_reason("rename"):
        for page, fixed in edits:
            _atomic_write(page, fixed)
        _atomic_write(dst, new_text)
        # The source's final content is already in `dst`, so unlinking it loses nothing —
        # unlike merge_page's loser, which is why that one needs its own snapshot.
        src.unlink()
    hist_src, hist_dst = HISTORY_DIR / old_wrel, HISTORY_DIR / new_wrel
    if hist_src.is_dir():
        # NOT mkdir(parents=True): a root-owned level inside wiki/.history/ means the
        # server can no longer write revisions for that page, and _snapshot_version
        # deliberately never raises, so history silently stops accumulating.
        _mkdir_inheriting(hist_dst.parent)
        shutil.move(str(hist_src), str(hist_dst))
        out["history_moved"] = True
    # index.md links by the old path and is deliberately not repointed, so it must be
    # REBUILT or the rename leaves the dead link the repoint used to fix.
    _rebuild_index({})
    _title_map_cache_reset()
    if not new_title:
        out["title_unchanged"] = True
        out["notes"].append(
            f'title: is unchanged — still "{out["new_title"]}". The autolinker matches the '
            f"TITLE, not the filename, so relink will link exactly what it linked before, "
            f"only to the new path. If you renamed this to stop a common word being "
            f"linked, set a new title as well.")
    out["notes"].append("run relink.py so prose naming the subject links to it again.")
    out["ok"] = True
    return out


def rename_section(old_names: "list[str]", new_name: str, dry_run: bool = False) -> dict:
    """Rename a heading across the wiki. See _rename_section_impl for the detail."""
    with write_reason("rename-section"):
        return _rename_section_impl(old_names, new_name, dry_run)


def _rename_section_impl(old_names: "list[str]", new_name: str, dry_run: bool = False) -> dict:
    """Rename one section heading across the whole wiki, merging synonyms into it.

    The wiki's section names are its vocabulary, and the vocabulary drifts: the live wiki
    carried "Positions" on 466 entity pages, "Positions" on 110 and "Key
    Positions" on 25 — one idea under three names, so no reader and no tool can find all
    of it. This collapses a cluster into the name you have chosen.

    Renaming is only interesting when the target already exists on the same page. Then it
    is a merge, and merges need judgment, so this applies exactly the ladder
    find_duplicate_sections uses and refuses to invent more:

      no collision  the heading is renamed in place
      empty         one of the two has no body    -> keep the one with content
      identical     they say the same thing       -> keep one
      contained     one body contains the other   -> keep the container

    Anything else is left alone and reported. Two sections with genuinely different
    content under one idea are a real merge; choosing what survives is not mechanical, and
    a tool that guessed would quietly lose text.

    Heading level is preserved — a `### Key Positions` nested under something stays at
    level 3. Matching is on the normalized key, so "Claims and Positions" and
    "Positions:" are both caught.
    """
    wanted = {_norm_heading(n) for n in old_names if n.strip()}
    target = _norm_heading(new_name)
    result = {"renamed": [], "merged": [], "needs_human": [], "pages": 0}
    if not wanted or not new_name.strip():
        return result

    for f in wiki_pages():
        rel = f.relative_to(WIKI_DIR).as_posix()
        if f.name == "index.md" or rel == "log.md":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", text, re.DOTALL)
        fm, body = (fm_m.group(1), text[fm_m.end():]) if fm_m else ("", text)

        marks = list(re.finditer(r"^(#{1,6})[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE))
        spans = []                       # (index, level, name, body_start, body_end)
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
            spans.append((i, len(m.group(1)), m.group(2).strip(), m.start(), m.end(), end))
        hits = [sp for sp in spans if _norm_heading(sp[2]) in wanted]
        if not hits:
            continue
        result["pages"] += 1
        existing = [sp for sp in spans if _norm_heading(sp[2]) == target]

        if not existing and len(hits) == 1:
            _, lvl, name, h_start, h_end, _ = hits[0]
            new_body = body[:h_start] + "#" * lvl + " " + new_name + body[h_end:]
            result["renamed"].append(f"{rel}: '{name}' -> '{new_name}'")
            if not dry_run:
                _atomic_write(f, fm + new_body)
            continue

        # A collision (or two old names on one page): only the safe ladder.
        keep = existing[0] if existing else hits[0]
        others = [sp for sp in hits if sp is not keep]
        keep_text = body[keep[4]:keep[5]].strip()       # heading_end .. section_end
        droppable, why = [], ""
        for sp in others:
            other = body[sp[4]:sp[5]].strip()
            if not other:
                droppable.append(sp); why = "empty"
            elif not keep_text:
                droppable = []; break          # the survivor is the empty one — not mechanical
            elif _norm_heading(other) == _norm_heading(keep_text) or other == keep_text:
                droppable.append(sp); why = "identical"
            elif other in keep_text:
                droppable.append(sp); why = "contained"
        if len(droppable) != len(others):
            result["needs_human"].append(
                f"{rel}: '{others[0][2]}' and '{keep[2]}' both have content — merge by hand, "
                f"then rerun")
            continue

        cut = sorted([(sp[3], sp[5]) for sp in droppable], reverse=True)
        new_body = body
        for a, b in cut:
            new_body = new_body[:a] + new_body[b:]
        if not existing:
            m2 = re.search(r"^(#{1,6})[ \t]*" + re.escape(keep[2]) + r"[ \t]*$",
                           new_body, re.MULTILINE)
            if m2:
                new_body = (new_body[:m2.start()] + "#" * len(m2.group(1)) + " " + new_name
                            + new_body[m2.end():])
        result["merged"].append(
            f"{rel}: folded {len(droppable)} copy/copies into '{new_name}' ({why})")
        if not dry_run:
            _atomic_write(f, fm + new_body)
    return result


def promote_lead_to_opener(dry_run: bool = False) -> dict:
    """Give pages their template opener. See _promote_lead_to_opener_impl."""
    with write_reason("promote-opener"):
        return _promote_lead_to_opener_impl(dry_run)


def _promote_lead_to_opener_impl(dry_run: bool = False) -> dict:
    """Give an entity/concept page the opener its template requires, where the text for it
    is already on the page.

    The opener — ## Overview on an entity, ## Definition on a concept — is required at
    create_file, and nothing adds one afterwards, so pages written before that check (736
    of them) will never acquire one on their own. Every ingest that touches such a page
    pays for it: the agent asks for the section the schema promises, misses, and spends a
    round recovering.

    Most of those pages are not missing the prose, only the heading. A page reading

        # Lee Jae Myung

        Lee Jae Myung is the President of South Korea...

        ## Political Career & Foreign Relations

    already opens with exactly what Overview is for; the text is just untitled, so no tool
    can address it and no reader of the outline can see it. This promotes that lead
    paragraph to a proper heading. It moves nothing, rewrites nothing, and invents nothing
    — it inserts one line.

    A page with no lead text is left alone and reported. Its first section is something
    like "Background & Leadership", which is not an overview, and renaming it would be a
    lie about what it contains; writing an overview from scratch is authorship, not repair,
    and belongs to the model or to you.
    """
    result = {"pages": 0, "promoted": [], "needs_text": []}
    for f in wiki_pages():
        rel = f.relative_to(WIKI_DIR).as_posix()
        if f.name == "index.md" or rel == "log.md":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm_m = re.match(r"^(---\s*\n.*?\n---\s*\n)", text, re.DOTALL)
        if not fm_m:
            continue
        fm, body = fm_m.group(1), text[fm_m.end():]
        t_m = re.search(r"^type:[ \t]*(\S+)", fm, re.MULTILINE)
        opener = _OPENER.get(t_m.group(1).strip() if t_m else "")
        if not opener:
            continue
        title = _fm_title(fm)
        if any(_norm_heading(n) == _norm_heading(opener)
               for _, n in _page_section_names(body, title)):
            continue                                   # already has its opener
        result["pages"] += 1

        # Everything before the first H2+ heading, minus the page's own H1 line.
        first = re.search(r"^#{2,6}[ \t]*\S", body, re.MULTILINE)
        head = body[:first.start()] if first else body
        rest = body[first.start():] if first else ""
        lead = re.sub(r"\A\s*#[ \t]*\S[^\n]*\n", "", head).strip()
        h1 = head[:len(head) - len(head.lstrip())] + (
            re.match(r"\A\s*(#[ \t]*\S[^\n]*\n)", head).group(1)
            if re.match(r"\A\s*#[ \t]*\S[^\n]*\n", head) else "")

        if len(lead) < 40:
            result["needs_text"].append(
                f"{rel}: no {opener} and no lead paragraph to promote"
                + (f" (first section is {_page_section_names(body, title)[0][1]!r})"
                   if _page_section_names(body, title) else ""))
            continue

        new_body = f"{h1}\n## {opener}\n\n{lead}\n\n{rest}" if h1 else \
                   f"## {opener}\n\n{lead}\n\n{rest}"
        result["promoted"].append(f"{rel}: promoted {len(lead):,} chars of lead to ## {opener}")
        if not dry_run:
            _atomic_write(f, fm + new_body)
    return result


def unlink_headings(dry_run: bool = False) -> dict:
    """Strip links out of headings. See _unlink_headings_impl."""
    with write_reason("unlink-headings"):
        return _unlink_headings_impl(dry_run)


def _unlink_headings_impl(dry_run: bool = False) -> dict:
    """Strip markdown link syntax out of headings, keeping the display text.

    "## [Atheism](../sources/atheism-wikipedia-2026.md)" becomes "## Atheism". The link
    makes the section unreachable by the tools that address sections by heading text, and
    the target is not lost: the same subject is linked from the prose underneath, or will
    be the next time relink.py runs over the page.

    The write paths refuse these now. This is for the pages damaged before that, and it is
    purely mechanical — the display text is exactly the heading the section should have
    had, so there is nothing to decide. Goes through _atomic_write, so every page changed
    keeps a history entry and is revertable.
    """
    result = {"pages": 0, "headings": 0, "detail": []}
    head_re = re.compile(r"^(#{1,6}[ \t]*)(.*\]\(.*)$", re.MULTILINE)
    for f in wiki_pages():
        if f.name == "index.md" or f == WIKI_DIR / "log.md":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fixed = []

        def _strip(m):
            plain = _MD_LINK_RE.sub(r"\1", m.group(2)).strip()
            if plain == m.group(2).strip():
                return m.group(0)
            fixed.append((m.group(2).strip(), plain))
            return m.group(1) + plain

        new = head_re.sub(_strip, text)
        if not fixed:
            continue
        result["pages"] += 1
        result["headings"] += len(fixed)
        rel = f.relative_to(WIKI_DIR).as_posix()
        for before, after in fixed:
            result["detail"].append(f"{rel}: {before!r} -> {after!r}")
        if not dry_run:
            _atomic_write(f, new)
    return result


def session_touched_pages() -> list:
    """Absolute paths of every wiki page the CURRENT session wrote, source page included.

    The post-ingest chain runs on the worker thread that ran the agent, so the
    thread-local session context is still the one that did the work. An empty list means
    "no session here", and every caller treats that as *sweep the wiki* rather than
    *check nothing* — being wrong in the cheap direction, since a sweep is slow and
    skipping the checks entirely is how damage goes unreported.
    """
    try:
        ctx = _ctx()
        rel = list(ctx._session_entity_pages) + list(ctx._session_updated_pages)
        if ctx._current_source_page:
            rel.append(ctx._current_source_page)
    except Exception:
        return []
    out, seen = [], set()
    for r in rel:
        p = (WIKI_DIR / r) if not str(r).startswith(str(WIKI_DIR)) else Path(r)
        k = str(p)
        if k not in seen and p.is_file():
            seen.add(k)
            out.append(p)
    return out


def heal_pages(dry_run: bool = False, only=None) -> dict:
    """Repair frontmatter across the wiki, or across `only` if given.

    `only` is a list of paths — the pages one ingest touched. The whole-wiki sweep still
    runs at startup; this is about not repeating it after every single article.
    """
    with write_reason("heal"):
        return _heal_pages_impl(dry_run, only=only)


def _heal_pages_impl(dry_run: bool = False, only=None) -> dict:
    """Repair mechanically-fixable page defects across the whole wiki.

    Runs in the post-ingest chain next to _fix_wiki_links (which already auto-repairs bad
    relative links) and at server startup, so defects are corrected rather than merely
    reported by _validate_ingest / /wiki/lint. Before this, a page damaged once kept
    being flagged after every single ingest forever, because the write-time guards in
    _update_file only fire on pages that ingest happens to touch.

    Only fixes defects with a single mechanically-correct answer:
      - missing created:/updated: -> the file's own mtime (the real creation date is
        unknowable after the fact, and mtime is precisely what updated: means)
      - missing tags:/sources:    -> empty list, matching what create_file writes
      - about:reader?url=...      -> the real article URL it wraps

    Deliberately NOT healed: missing title: or type:, which carry meaning that cannot be
    guessed. Those are returned in "manual" so validation still surfaces them.
    """
    import datetime as _dt
    result = {"pages": 0, "frontmatter": 0, "reader_urls": 0, "manual": [],
              "types_healed": 0, "stale_openers": []}

    targets = []
    if only is not None:
        # Scoped to the pages one ingest touched. The whole-wiki sweep still runs at
        # startup, which is what makes this safe: a defect anywhere is still found, just
        # not re-found after every single article. Measured at 13,000 pages the sweep is
        # 2.6s, and an ingest touches ~20 — so ~99.8% of that was re-reading pages this
        # ingest never looked at, with the server blocked for the duration.
        targets = [(Path(f), True) for f in only
                   if Path(f).is_file() and Path(f).name != "index.md"]
    else:
        for subdir in _HEAL_SUBDIRS:
            d = WIKI_DIR / subdir
            if d.is_dir():
                targets.extend((f, True) for f in sorted(d.glob("*.md")) if f.name != "index.md")
        # raw/ carries the same reader-mode URL from capture, but has no wiki frontmatter
        # contract — unwrap URLs there, don't impose created:/tags:/sources: on it.
        if RAW_DIR.is_dir():
            targets.extend((f, False) for f in sorted(RAW_DIR.glob("*.md")) if f.name != "index.md")

    for f, is_wiki_page in targets:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        new, n_url = _READER_URL_RE.subn(lambda m: _normalize_capture_url(m.group(0)), text)
        n_fm = 0

        if is_wiki_page:
            rel = str(f.relative_to(WIKI_DIR))
            fm = re.match(r"^---\s*\n(.*?)\n---", new, re.DOTALL)
            if not fm:
                result["manual"].append(f"{rel}: no frontmatter block")
            else:
                keys = {l.split(":", 1)[0].strip() for l in fm.group(1).splitlines() if ":" in l}
                missing_core = [k for k in ("title", "type") if k not in keys]
                if missing_core:
                    result["manual"].append(f"{rel}: missing {', '.join(missing_core)} (not auto-fillable)")
                # A type: that picked up trailing junk — "concept}EX_HEAT_CP",
                # "source,url:" — still has the real type at the front, because whatever
                # corrupted it appended rather than replaced. Recoverable without
                # guessing: take the leading identifier and keep it only if it is a real
                # type. Anything else is left for a human, since inventing a page's type
                # would be a guess.
                _t = re.search(r"^type:[ \t]*(\S+)\s*$", fm.group(1), re.MULTILINE)
                if _t and _t.group(1) not in _VALID_PAGE_TYPES:
                    _lead = re.match(r"[A-Za-z][A-Za-z0-9_-]*", _t.group(1))
                    _val = _lead.group(0).lower() if _lead else ""
                    if _val in _VALID_PAGE_TYPES:
                        log.info("heal_pages: %s had type %r — repairing to %r",
                                 rel, _t.group(1), _val)
                        new = _set_fm_field(new, "type", f"type: {_val}")
                        n_fm += 1
                    else:
                        result["manual"].append(
                            f"{rel}: type is {_t.group(1)!r}, not one of "
                            f"{', '.join(sorted(_VALID_PAGE_TYPES))} (not auto-fillable)")

                # **A valid type that disagrees with the directory it is in.** Asked for
                # after *"I can't trust that the distinction between the 2 types has been
                # honored, so let's do the best we can"* — the live wiki has people in
                # `concepts/` and organisations there too, and `rename_page.py` moved
                # pages between directories for months without carrying `type:` along.
                #
                # **The directory is the ground truth and the field is a claim about it.**
                # Every link to the page encodes the directory; `_resolve_page` searches by
                # directory; the page's own relative links are computed from it. The field
                # is read by `_OPENER`, `section_inventory.py` and `bleeding_titles.py`,
                # and none of them can move a file. So where the two disagree, the one that
                # cannot be wrong without the page being unreachable wins — and the repair
                # has exactly one answer, which is why it is absorbed rather than reported
                # (principle 1).
                #
                # The page's OPENER is deliberately left alone. Renaming `## Definition` to
                # `## Overview` is a content edit, `promote_openers.py` is the tool for it,
                # and doing it inside a startup sweep over 13,000 pages would bury a real
                # change in a metadata pass. The count is logged so it can be acted on.
                # Re-read after any repair above, so a page needing BOTH fixes gets them
                # in ONE pass. As an `elif` this ran only when the value was already
                # clean, and `type: concept}EX_HEAT_CP` in entities/ took two sweeps.
                _t2 = re.search(r"^type:[ \t]*(\S+)\s*$", new, re.MULTILINE)
                if _t2 and _t2.group(1) in _VALID_PAGE_TYPES:
                    _want = _DIR_PAGE_TYPE.get(f.parent.name)
                    if _want and _t2.group(1) != _want:
                        log.info("heal_pages: %s is in %s/ but says type: %s — "
                                 "healing to %s", rel, f.parent.name, _t2.group(1), _want)
                        new = _set_fm_field(new, "type", f"type: {_want}")
                        n_fm += 1
                        result["types_healed"] = result.get("types_healed", 0) + 1
                        _op = _OPENER.get(_want)
                        _wr = {"entity": "Definition", "concept": "Overview"}.get(_want)
                        if _op and _wr and re.search(
                                r"^#{2,6}[ \t]*" + _wr + r"[ \t]*$", new, re.MULTILINE):
                            result.setdefault("stale_openers", []).append(rel)

                # The page's own H1. Derivable from title:, so it is filled rather than
                # reported — and because heal_pages runs at startup and after every
                # ingest, pages written before this rule acquire one on their own.
                _t_m = _fm_title(fm.group(1))
                if _t_m:
                    _fm_end = re.match(r"^---\s*\n.*?\n---\s*\n", new, re.DOTALL)
                    if _fm_end:
                        _healed = ensure_h1(new[_fm_end.end():], _t_m)
                        if _healed != new[_fm_end.end():]:
                            new = new[:_fm_end.end()] + _healed
                            n_fm += 1

                # A section written as `# Name` instead of `## Name`. Unaddressable by
                # every section tool, so the only way to fix such a page was a whole-page
                # rewrite — which is how one page traded two bad headings for half its
                # sourced detail.
                _fm_end_h = re.match(r"^---\s*\n.*?\n---\s*\n", new, re.DOTALL)
                if _fm_end_h:
                    _t_for_h1 = _fm_title(new)
                    _demoted_body, _demoted = demote_stray_h1s(
                        new[_fm_end_h.end():], _t_for_h1)
                    if _demoted:
                        log.info("heal_pages: %s had %d section(s) at level 1 — demoted to "
                                 "'##': %s", rel, len(_demoted), ", ".join(_demoted))
                        new = new[:_fm_end_h.end()] + _demoted_body
                        n_fm += 1

                # A title: line that is not a correctly quoted scalar — backticks, or the
                # unescaped inner quote create_file used to write. Re-rendering it from
                # its own canonical reading has one answer, and it has to happen here
                # because the title feeds _build_title_map: a page whose title carries a
                # backtick is invisible to the autolinker until the line is fixed.
                _ti = re.search(r"^title:[ \t]*(.*?)[ \t]*$", fm.group(1), re.MULTILINE)
                if _ti and _ti.group(1).strip():
                    _canon_t = f"title: {fm_quote(fm_scalar(_ti.group(1)))}"
                    if _canon_t != f"title: {_ti.group(1).strip()}":
                        log.info("heal_pages: %s had title %r — normalized to %r",
                                 rel, _ti.group(1).strip(), _canon_t)
                        new = _set_fm_field(new, "title", _canon_t)
                        n_fm += 1

                # A double-escaped `\uXXXX` that reached disk before the parse site
                # decoded them. Absorbed rather than reported (principle 1): the escape
                # names exactly one character, so there is nothing to decide — and
                # prevention alone would freeze every page already carrying one, which is
                # the lesson `_MANGLED_URL_RE` and `_unlink_in_code` each paid for. The
                # whole page goes through it, frontmatter included, because `title:` is
                # where it was reported and the body carries the same escapes.
                _unesc, _n_unesc = _decode_stray_escapes(new)
                if _n_unesc:
                    log.info("heal_pages: %s had %d literal \\uXXXX escape(s) — decoded",
                             rel, _n_unesc)
                    new = _unesc
                    n_fm += 1
                    result["escapes_decoded"] = (
                        result.get("escapes_decoded", 0) + _n_unesc)

                # A link from this page to ITSELF, which `merge_page`'s repoint loop made
                # whenever the survivor already linked to the loser. Absorbed rather than
                # reported, per principle 1: a link to the page you are reading has one
                # right answer and there is nothing to decide. Prevention alone would
                # freeze every page already carrying one — the same lesson as the escapes
                # above — and this one was found by hand on two live pages, so the wiki
                # already has them. Idempotent by construction: once a self-link is plain
                # text or a bare fragment there is nothing left to match.
                _nos, _n_self, _n_frag = strip_self_links(f, new)
                if _n_self or _n_frag:
                    log.info("heal_pages: %s linked to itself %d time(s) — %d stripped, "
                             "%d kept as #fragment", rel, _n_self + _n_frag,
                             _n_self, _n_frag)
                    new = _nos
                    n_fm += 1
                    result["self_links_fixed"] = (
                        result.get("self_links_fixed", 0) + _n_self + _n_frag)

                # A tags: line carrying markdown backticks or mismatched quotes. Stripping
                # the wrapping punctuation off a tag has exactly one answer, so it is
                # healed rather than reported — and it has to be healed here, because
                # _collect_tags feeds every page's tags back to the next ingest: repairing
                # one page by hand leaves every other page still teaching the model the
                # broken spelling.
                _tg = re.search(r"^tags:.*$", fm.group(1), re.MULTILINE)
                if _tg:
                    _canon = render_tags_line(parse_tags_line(_tg.group(0)))
                    if _canon != _tg.group(0):
                        log.info("heal_pages: %s had tags %r — normalized to %r",
                                 rel, _tg.group(0), _canon)
                        new = _set_fm_field(new, "tags", _canon)
                        n_fm += 1

                # A Timeline written by hand at create_file time, in a shape the tool did
                # not recognise, with the tool's own restatement of the same facts sitting
                # underneath it. Mechanically fixable — one format, sorted, restatements
                # folded — so it is fixed here rather than reported, and every page
                # written before the loose parser existed heals on the next startup.
                # Source pages are immutable to the LLM after creation, so an existing
                # page's lookup lists can only be ordered here. Sorting is idempotent, so
                # this settles on the first pass and never writes again.
                _sorted = sort_lookup_lists(new)
                if _sorted != new:
                    log.info("heal_pages: %s had unsorted Entities/Concepts — alphabetized",
                             rel)
                    new = _sorted
                    n_fm += 1

                _tl = normalize_timeline(new)
                if _tl != new:
                    log.info("heal_pages: %s had a mixed or duplicated Timeline — normalized", rel)
                    new = _tl
                    n_fm += 1

                mtime = _dt.date.fromtimestamp(f.stat().st_mtime).isoformat()
                for field, value in (("created", mtime), ("updated", mtime),
                                     ("tags", "[]"), ("sources", "[]")):
                    if field not in keys:
                        new = _set_fm_field(new, field, f"{field}: {value}")
                        n_fm += 1

        if new == text:
            continue
        result["pages"] += 1
        result["frontmatter"] += n_fm
        result["reader_urls"] += n_url
        if not dry_run:
            _atomic_write(f, new)
            log.info("heal_pages: %s — %s", f.name,
                     ", ".join(filter(None, [f"{n_fm} frontmatter field(s)" if n_fm else "",
                                             f"{n_url} reader URL(s)" if n_url else ""])))
    return result


def heal_index_if_stale() -> None:
    """Rebuild wiki/index.md if any wiki page is newer than it — call at startup."""
    index_path = WIKI_DIR / "index.md"
    index_mtime = index_path.stat().st_mtime if index_path.exists() else 0.0
    stale = False
    for subdir in ("sources", "entities", "concepts", "synthesis"):
        d = WIKI_DIR / subdir
        if not d.is_dir():
            continue
        for f in d.glob("*.md"):
            if f.name != "index.md" and f.stat().st_mtime > index_mtime:
                stale = True
                break
        if stale:
            break
    if stale:
        log.info("wiki/index.md is stale — rebuilding on startup")
        _rebuild_index({})


# Typographic variants that mean the same character. A source article writes "Noah’s Ark
# Scans" with a curly apostrophe and the page gets created as "Noah's Ark Scans" with a
# straight one, so the autolinker — which matches the title literally — silently skipped
# it while every other name in the same list linked. Same trap for quotes and dashes.
# A letter and its accented forms are the same letter for every COMPARISON this file
# makes. Reported as *"ingest wanted Peter but page is Péter Magyar"* — the page existed,
# the resolver said NO PAGE, and prose spelling the name without its accent went unlinked.
#
# **The accent was being DELETED rather than folded**, which is the worse half and was not
# in the report: `[^a-z0-9]+` turned "Péter Magyar" into `p ter magyar` for the comparison
# key and `p-ter-magyar` for the filename, so one name became two words. The resolver was
# not merely missing a match, it was comparing a mangled string — and a new page would have
# been filed under a slug nobody would type.
#
# Non-decomposable letters need their own table: NFKD decomposes é to "e" + a combining
# mark, but ø, ł, đ, ß, æ and þ carry no combining mark at all and come through unchanged.
_FOLD_EXTRA = {
    "ø": "o", "œ": "oe", "æ": "ae", "ł": "l", "đ": "d", "ð": "d", "þ": "th",
    "ß": "ss", "ı": "i", "ŧ": "t", "ħ": "h", "ŋ": "n", "ĸ": "k",
}


def _fold_diacritics(s: str) -> str:
    """Latin letters reduced to their unaccented base: "Péter" → "Peter", "Łódź" → "Lodz".

    Case is left alone — callers lowercase for their own reasons and folding here as well
    would hide which of them needed it.
    """
    # The fast path, and it is not a micro-optimization: this runs per LINE on every
    # autolink and per title on every candidate, so a 119KB page against 9,600 titles
    # would pay NFKD hundreds of thousands of times. Plain ASCII cannot contain an accent
    # or a ligature, so there is nothing to fold and the answer is the input.
    if s.isascii():
        return s
    import unicodedata
    out = []
    for ch in unicodedata.normalize("NFKD", s):
        if unicodedata.combining(ch):
            continue                      # the accent itself, now a separate character
        rep = _FOLD_EXTRA.get(ch.lower())
        if rep is None:
            out.append(ch)
        else:
            out.append(rep.upper() if ch.isupper() else rep)
    return "".join(out)


_FLEX_GROUPS = ("'’‘ʼ", '"“”', "-–—")
_FLEX_CHARS = {ch: "[" + re.escape(g) + "]" for g in _FLEX_GROUPS for ch in g}
# A comma inside a title is optional in the text. Same class of silent miss as the
# apostrophe above, and it fails WORSE than a miss: the page is "University of California,
# Merced", an article writes "University of California Merced", the long title does not
# match — and the SHORTER "University of California" then does, so the sentence about the
# campus is linked to the whole system. A wrong link that resolves, which nothing reports.
#
# Only the direction that is safe. A comma in the TITLE may be absent from the text; a
# space in the title is NOT allowed to match a comma in the text, because "attended by
# Smith, Johnson and Lee" would then link "Smith, Johnson" to a page about one person of
# that name. Titles carry the punctuation of a formal name; prose carries the punctuation
# of a sentence, and only one of those is safe to relax.
_FLEX_CHARS[","] = ",?"

# And an accented letter matches its unaccented base, in either direction. Reported as
# *"ingest wanted Peter but page is Péter Magyar. I added the alias, but maybe there's a
# better way?"* — there is, because an alias is the wrong tool here twice over: it has to
# be added by hand for every accented name in a growing wiki, and `aliases:` is documented
# as a human override for a name the page does NOT carry, while "Peter Magyar" is the same
# name with the accent dropped the way prose drops it.
#
# Generated rather than listed. Every Latin letter whose NFKD decomposition starts with
# a base letter joins that base's family, so one table covers é è ê ë ē ė ę ě and the next
# alphabet without a code change — a hand-written list is the second place to forget.
_FLEX_FAMILIES: dict = {}
for _cp in list(range(0x00C0, 0x0250)) + list(range(0x1E00, 0x1F00)):
    _ch = chr(_cp)
    _base = _fold_diacritics(_ch)
    # One base letter only: ß folds to "ss" and æ to "ae", which cannot sit in a character
    # class. They are handled below as alternations instead.
    if len(_base) == 1 and _base.isascii() and _base.isalpha() and _base != _ch:
        _FLEX_FAMILIES.setdefault(_base.lower(), set()).add(_ch)
        _FLEX_FAMILIES.setdefault(_base.lower(), set()).add(_base.lower())
for _base, _members in _FLEX_FAMILIES.items():
    # Lower and upper forms both, since the regex is IGNORECASE but a character class is
    # matched literally — [eé] does not match "É" on its own.
    _cls = "[" + re.escape("".join(sorted(_members | {m.upper() for m in _members}))) + "]"
    for _m in _members:
        _FLEX_CHARS.setdefault(_m, _cls)
        _FLEX_CHARS.setdefault(_m.upper(), _cls)
# The multi-letter folds, one direction only — a title carrying ß may be written "ss" in
# the text. The reverse is NOT offered: letting a title's "ss" match a ß would make
# "Essen" match "Eßen", and more to the point a title's plain letters must not start
# matching ligatures nobody wrote.
for _one, _many in (("ß", "ss"), ("æ", "ae"), ("œ", "oe"), ("þ", "th")):
    _FLEX_CHARS[_one] = "(?:" + re.escape(_one) + "|" + _many + ")"
    _FLEX_CHARS[_one.upper()] = _FLEX_CHARS[_one]


def _esc_flex(word: str) -> str:
    """re.escape, but a typographic character matches any of its variants."""
    return "".join(_FLEX_CHARS.get(ch) or re.escape(ch) for ch in word)


def _title_alts(title: str, include_bare: bool = True) -> str:
    """
    Return a regex alternation string matching `title` bare OR with exactly one
    contiguous sub-span of words already wrapped in a markdown link.
    This lets the autolinker upgrade partial links like
      'CASA of [Monterey County](url)' → '[CASA of Monterey County](new_url)'.

    `include_bare=False` returns ONLY the already-linked forms, which is what the upgrade
    pass needs — see _title_upgrade_re for why that cannot ride along in group 2.
    """
    import re
    words = title.split()
    n = len(words)

    def _esc(ws: list) -> str:
        return r"\s+".join(_esc_flex(w) for w in ws)

    alts = [_esc(words)] if include_bare else []  # bare match
    for s in range(n):
        for e in range(s + 1, n + 1):
            if s == 0 and e == n:
                continue  # whole title already linked — skip
            pre, span, post = words[:s], words[s:e], words[e:]
            p = ""
            if pre:  p += _esc(pre) + r"\s+"
            p += r"\[" + _esc(span) + r"\]\([^)]*\)"
            if post: p += r"\s+" + _esc(post)
            alts.append(p)
    return "(?:" + "|".join(alts) + ")" if alts else ""


_title_upgrade_cache: dict = {}   # title -> compiled upgrade regex (or None)
_UPGRADE_PENDING = object()      # "not compiled yet", distinct from "no upgrade possible"


def _build_title_regex(title: str):
    """Compile and cache this title's combined link/match pattern.

    Split out of `_autolink`'s loop so it can be called at the point of USE rather than
    once per candidate title — see the lazy-compilation note at the substitution site.
    """
    combined = _title_regex_cache.get(title)
    if combined is None:
        combined = re.compile(
            r"(" + _LINK_G1 + r"|" + _BARE_URL + r"|" + _BARE_PATH
            + r"|" + _CODE_SPAN + r")"
            r"|(?<!\w)(" + _title_alts(title) + r")(?!\w)",
            re.IGNORECASE,
        )
        _title_regex_cache[title] = combined
    return combined


def _title_upgrade_re(title: str):
    """Match this title where a sub-span of it is ALREADY linked. None for one-word titles.

    Group 1 of the combined regex wins at every position, which is the invariant that
    keeps the autolinker out of existing links. It also means an upgrade is only reachable
    when the phrase has bare words BEFORE the linked part: in "CASA of [Monterey
    County](url)" group 2 starts matching at "CASA", before the "[", so it wins. In
    "[New York University](url) Langone Health" the linked span starts the phrase, so
    group 1 matches at that position and returns it unchanged — group 2 is never tried,
    and the short link is frozen there permanently.

    That is not hypothetical: a source page's ## Entities list was linked while only
    New York University had a page, the Langone Health page was created twenty rounds
    later in the same ingest, and the re-autolink at done() could not fix it. Nor could
    any later relink sweep.

    So the already-linked forms get their own pass, ahead of the combined regex. They are
    safe to run unprotected because every alternative contains this title's literal words
    AND markdown link syntax — it cannot match arbitrary prose, and it cannot match inside
    an unrelated link's display text, which has no "](" of its own.
    """
    if title in _title_upgrade_cache:
        return _title_upgrade_cache[title]
    rx = None
    words = title.split()
    if len(words) > 1:
        # The title's words in order with link syntax allowed around any of them, but
        # with AT LEAST ONE word definitely linked. _title_alts only describes one
        # contiguous linked sub-span, so it cannot see "[Planned Parenthood](…) of
        # [California](…)" — two separate links inside one name — and that shape is the
        # common one: a source page lists an entity before its page exists, the autolinker
        # links the two halves it does know, and nothing can ever put them together.
        #
        # One alternative per word, each pinning that word as linked. Making every piece
        # optional instead was simpler and cost 3x: the pattern then matched BARE text as
        # well, so it fired on every ordinary occurrence and the replacer threw each match
        # away — a full regex pass and a bracket scan per mention, for nothing. Pinning
        # one word means a bare phrase matches no alternative at all.
        def _opt(w):
            return r"(?:\[)?" + _esc_flex(w) + r"(?:\]\([^)]*\))?"

        def _pin(ws):
            # A link wraps a contiguous SPAN, not a word: "[New York University](x)" is
            # one link over three words, so pinning per word matched none of it.
            return r"\[" + r"\s+".join(_esc_flex(w) for w in ws) + r"\]\([^)]*\)"

        alts = []
        n = len(words)
        for i in range(n):
            for j in range(i + 1, n + 1):
                parts = ([_opt(w) for w in words[:i]] + [_pin(words[i:j])]
                         + [_opt(w) for w in words[j:]])
                alts.append(r"\s+".join(parts))
        rx = re.compile(r"(?<![\w\[])(?:" + "|".join(alts) + r")(?!\w)", re.IGNORECASE)
    _title_upgrade_cache[title] = rx
    return rx


def _parse_title_fields(text: str) -> "tuple[str | None, list[str], bool, bool]":
    """Extract (title, aliases, no_autolink, deprecated) from a page's frontmatter.

    Shared by _build_title_map and _atomic_write's cache-invalidation check, so the two
    never disagree about which fields the title map actually depends on.
    """
    import re
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return None, [], False, False
    fm_lines = m.group(1).splitlines()
    title = None
    aliases: list[str] = []
    no_autolink = False
    deprecated = False
    i = 0
    while i < len(fm_lines):
        line = fm_lines[i]
        if line.startswith("title:"):
            # fm_scalar, not .strip('"'): that removed EVERY quote at both ends, so an
            # unescaped title: "The "Big Lie"" lost a closing quote here while the other
            # readers kept it, and the autolinker used this truncated one.
            title = fm_scalar(line.split(":", 1)[1])
        elif line.startswith("no_autolink:"):
            val = line.split(":", 1)[1].strip().lower()
            no_autolink = val in ("true", "yes", "1")
        elif line.startswith("deprecated:"):
            deprecated = line.split(":", 1)[1].strip().lower() in ("true", "yes", "1")
        elif line.startswith("aliases:"):
            rest = line.split(":", 1)[1].strip()
            if rest.startswith("["):
                import json
                try:
                    aliases = [fm_scalar(a) for a in json.loads(rest)]
                except Exception:
                    # Not valid JSON — a backtick or a stray quote in the list is enough.
                    # Falling through to [] would drop every alias on the page silently,
                    # so parse it the tolerant way instead.
                    aliases = [fm_scalar(a) for a in rest.strip("[]").split(",")
                               if fm_scalar(a)]
            else:
                j = i + 1
                while j < len(fm_lines) and fm_lines[j].startswith("- "):
                    aliases.append(fm_scalar(fm_lines[j][2:]))
                    j += 1
        i += 1
    return title, aliases, no_autolink, deprecated


_sweep_tl = threading.local()   # deliberately NOT _tl: init_session() resets that, and a
                                # sweep is not a session — a relink that happened to start
                                # one would silently lose its suppression mid-run.


def _in_title_map_sweep() -> bool:
    """Is this thread inside a single-writer sweep that owns the title map?"""
    return getattr(_sweep_tl, "title_map", False)


@contextlib.contextmanager
def title_map_sweep():
    """Suppress _build_title_map's mtime backstop for a sweep that is the only writer.

    The backstop stat()s every page on every cache hit, to catch a write that reached
    wiki/ without going through _atomic_write. That is cheap once and quadratic over a
    whole-wiki sweep: relink_all builds the map once up front and every page reuses it,
    but each of those N pages re-stats all N pages to establish that nothing moved —
    20,000 x 20,000 = 400 million stat() calls, measured at 42 minutes of pure scanning,
    to answer a question the sweep already knows the answer to.

    Why suppressing it is sound rather than merely faster: inside the sweep every write
    goes through _atomic_write, which records the mtime it just wrote (so a body-only
    write is vetted) and sets _title_map_cache = None outright when a title, alias or
    no_autolink field actually changes. The cache is therefore maintained by the writing
    path, not by the scan — the scan exists only for writers that bypass _atomic_write,
    and inside this block there are none from this thread.

    What it gives up, stated rather than implied: a bypass write from ANOTHER process
    during the sweep is not noticed until the sweep ends, where normally it is caught on
    the very next call. That is the one pinned behaviour this changes, and it is scoped to
    a block that already assumes single-writer — a whole-wiki relink against a second
    writer is unsafe for reasons that have nothing to do with this cache.

    Thread-local, so a sweep on the job-queue worker cannot switch the backstop off for an
    ingest or a page view being served on another thread.
    """
    prev = getattr(_sweep_tl, "title_map", False)
    _sweep_tl.title_map = True
    try:
        yield
    finally:
        _sweep_tl.title_map = prev


def _build_title_map() -> list[tuple[str, str]]:
    """Return the cached [(title_or_alias, wiki_rel_path)] map, building it if needed.

    Sorted longest-title-first (the autolinker depends on this so longer titles win).
    Invalidated by _atomic_write whenever a page's title/aliases/no_autolink actually
    changes. As a backstop against any write path that reaches wiki/ without going
    through _atomic_write, every cache hit also does a cheap mtime scan (stat() only, no
    file reads — ~20ms at a few thousand pages) and force-rebuilds if anything on disk is
    newer than the cache. This is the same "detect drift, don't trust the cache blindly"
    principle as heal_index_if_stale() for wiki/index.md, sized for a cache that lives in
    memory rather than on disk.
    """
    import re
    global _title_map_cache, _title_regex_cache, _title_tokens_cache, _title_map_built_at, _vetted_mtimes, _no_autolink_titles, _lookup_canon_cache
    if _title_map_cache is not None:
        # Inside an explicit single-writer sweep the scan is pure waste: every write the
        # sweep makes goes through _atomic_write, which vets its own mtime and invalidates
        # the cache outright on a title change, so the cache is already maintained by the
        # path that is doing the writing. See title_map_sweep() for the full argument.
        if _in_title_map_sweep():
            return _title_map_cache
        stale = False
        for subdir in ("entities", "concepts", "synthesis", "sources"):
            d = WIKI_DIR / subdir
            # os.scandir, not Path.glob + Path.stat(): same syscall per file, but no Path
            # object and no glob machinery per entry. This loop runs on EVERY cache hit
            # over every page in the wiki, so its constant factor is the whole cost —
            # measured 127ms -> 21ms at 20,000 pages, with identical behaviour.
            try:
                it = os.scandir(d)
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                continue
            with it:
                for entry in it:
                    name = entry.name
                    if name == "index.md" or not name.endswith(".md"):
                        continue
                    mtime = entry.stat().st_mtime
                    if mtime <= _title_map_built_at:
                        continue
                    # Newer than the cache — but exempt it if this exact mtime is one this
                    # process vetted in _atomic_write (a body-only write that provably didn't
                    # change title fields). Any OTHER touch — a bypass write from this or
                    # another process — leaves a different mtime and is still caught. resolve()
                    # only runs in this rare branch, so the common scan stays stat()-only.
                    if _vetted_mtimes.get(str(Path(entry.path).resolve())) == mtime:
                        continue
                    stale = True
                    break
            if stale:
                break
        if not stale:
            return _title_map_cache
        log.debug("title map cache stale (a wiki page changed outside _atomic_write) — rebuilding")
        _title_map_cache = None
    # _title_regex_cache and _title_tokens_cache are deliberately NOT cleared here, and
    # are pruned to the surviving titles at the bottom instead. Both are pure functions of
    # the title STRING — the pattern is _title_alts(title) plus module constants, the
    # tokens are the title's folded \w+ words — so neither depends on anything a rebuild
    # changes, and an entry for a title that still exists is still correct. Clearing them
    # made every rebuild re-pay cold compilation of the whole corpus (~17,500 patterns at
    # up to 105ms each for a seven-word name), which is what made a single stale-cache
    # rebuild cost an otherwise-warm autolink its 36.8s cold figure again.
    #
    # The comment this replaces was right about the hazard and wrong about the remedy: an
    # entry keyed by a renamed or removed title "would otherwise linger forever", which is
    # a MEMORY argument, not a correctness one, since lookups only ever happen for titles
    # in the current map. Pruning answers it exactly, and keeps the patterns that survive.
    #
    # _no_autolink_titles is rebuilt by the loop below because it is read from each page's
    # frontmatter — wiki state, not a function of the title — so it must still be cleared
    # here, before that loop repopulates it.
    _no_autolink_titles = set()
    _vetted_mtimes = {}  # superseded: the fresh watermark below covers everything on disk
    _title_map_built_at = time.time()  # captured before the scan, so a write that lands
                                        # mid-scan is still caught as stale on the next call

    raw: list[tuple[str, str]] = []   # (title_or_alias, wiki_rel_path_str)
    seen: set[str] = set()
    # sorted(), not bare glob(): glob yields directory order, which the filesystem is free
    # to change when files are rewritten. Two pages sharing a title are resolved
    # first-one-wins, so unsorted order means which page a title links to could differ
    # between two builds over an identical set of files — and the autolinker would then
    # rewrite those links back and forth on every pass, never converging.
    for subdir in ("entities", "concepts", "synthesis", "sources"):
        d = WIKI_DIR / subdir
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name == "index.md":
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
            title, aliases, no_autolink, deprecated = _parse_title_fields(text)
            # deprecated: true is documented as how a page is retired, and was honoured
            # nowhere — a retired page stayed in the map, so the autolinker kept linking
            # to it and lookup_titles kept telling the agent to update it. Leaving it out
            # is the whole of what the flag was supposed to mean.
            if title and not deprecated:
                wiki_rel = str(f.relative_to(WIKI_DIR))
                key = title.lower()
                if key not in seen:
                    seen.add(key)
                    raw.append((title, wiki_rel))
                    if no_autolink:
                        _no_autolink_titles.add(key)
                for alias in aliases:
                    if alias:
                        akey = alias.lower()
                        if akey not in seen:
                            seen.add(akey)
                            raw.append((alias, wiki_rel))
                            if no_autolink:
                                _no_autolink_titles.add(akey)
    # Longest title first so an overlapping longer title wins; the title itself as
    # tiebreak so equal-length titles have a fixed order rather than whatever order
    # they happened to be read in. Python's sort is stable, so without the tiebreak
    # the input order leaked straight through.
    raw.sort(key=lambda x: (-len(x[0]), x[0].lower()))
    _title_map_cache = raw
    # Drop cached patterns and token sets for titles that no longer exist, so a rename or
    # a merge cannot make these grow without bound across a long-running process. Done
    # here rather than by clearing above: every surviving title keeps its compiled
    # pattern, which is the whole point.
    _surviving = {t for t, _ in raw}
    if _title_regex_cache:
        _title_regex_cache = {k: v for k, v in _title_regex_cache.items()
                              if k in _surviving}
    if _title_tokens_cache:
        _title_tokens_cache = {k: v for k, v in _title_tokens_cache.items()
                               if k in _surviving}
    if _lookup_canon_cache:
        # Same argument as the two above: a pure function of the title STRING, so an entry
        # for a surviving title stays valid, and pruning is what stops a rename growing
        # these without bound.
        _lookup_canon_cache = {k: v for k, v in _lookup_canon_cache.items()
                               if k in _surviving}
    log.debug("built title map with %d entries", len(raw))
    return _title_map_cache


_LEGAL_SUFFIXES = {
    "company", "co", "corporation", "corp", "incorporated", "inc", "limited", "ltd",
    "llc", "llp", "lp", "plc", "gmbh", "ag", "nv", "bv", "sa", "pty",
}


def _slug_for(name: str) -> str:
    """The filename a page for `name` would use — the lowercase-hyphenated convention.

    Diacritics are folded rather than dropped, or "Péter Magyar" slugs to `p-ter-magyar`:
    the accent is not in `[a-z0-9]`, so it becomes a separator and splits the name in two.
    That also repairs `_resolve_page`'s filename fallback, which compares this slug against
    what is on disk.
    """
    return re.sub(r"-+", "-",
                  re.sub(r"[^a-z0-9]+", "-", _fold_diacritics(name).lower())).strip("-")


def _norm_name_key(name: str) -> str:
    """Comparison key for deciding whether two names mean the same page.

    Case, punctuation, spacing, "&" against "and", and acronyms written with periods:
    "A.I. Safety" and "AI Safety" are one subject, and treating them as two reported a
    page as never created moments after it had been updated.

    Deliberately NOT _norm_title_key, which also strips legal suffixes. That is right for
    *suggesting* a near-match to a human or a model, and wrong for resolving one
    automatically — it collapses "PG&E Corporation" into "PG&E", and a holding company
    and its subsidiary are two pages.
    """
    s = re.sub(r"\([^)]*\)", " ", _fold_diacritics(name).lower())
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"\b(?:[a-z] )+[a-z]\b", lambda m: m.group(0).replace(" ", ""), s)
    return re.sub(r"\s+", " ", s)


def _is_deprecated(wiki_rel: str) -> bool:
    """Is this page retired? Read from disk rather than the title map, because a retired
    page is deliberately absent from the map — and _resolve_page still has to find it, or
    lookup_titles says NO PAGE right before create_file says the path is taken."""
    try:
        return _parse_title_fields(
            (WIKI_DIR / wiki_rel).read_text(encoding="utf-8", errors="replace"))[3]
    except OSError:
        return False


def _initialism_tokens(name: str) -> list:
    """Words of a name, with runs of single letters glued into one token.

    "U.N. Security Council" tokenizes to [u, n, security, council], and a pair of
    one-letter tokens can never be an initialism of anything — the rule needs a run of at
    least two words. Gluing them gives [un, security, council], which is what the writer
    meant by the dots.
    """
    glued: list = []
    run: list = []
    for w in re.findall(r"[A-Za-z0-9]+", name.lower()) + [""]:
        if len(w) == 1:
            run.append(w)
            continue
        if run:
            glued.append("".join(run))
            run = []
        if w:
            glued.append(w)
    return glued


# A leading national qualifier: "U.S. Commission of Fine Arts" is the "Commission of Fine
# Arts". Written out so the set is auditable rather than a regex nobody can read.
#
# **"federal" and "national" are deliberately NOT here**, and the asymmetry is the reason.
# A false match does not produce a duplicate page — it sends the write to the WRONG page,
# which is worse than the duplicate this exists to prevent. "U.S." is a place and never
# part of what a body does; "National" and "Federal" are ordinary words inside formal
# names, and the remainder is often a real subject of its own ("National Gallery" /
# "Gallery", "National Review" / "Review", "National Front"). The observed duplicate was
# geographic, so the list is geographic. Add one when a real pair is observed, not on the
# strength of it looking similar.
_JURISDICTION_PREFIXES = (
    "u.s.", "us", "u s", "united states", "united states of america",
    "u.k.", "uk", "united kingdom",
)


def _jurisdiction_match(a: str, b: str) -> bool:
    """True when two names differ only by a leading national qualifier.

    **Observed creating a duplicate page.** An ingest updated
    `entities/commission-of-fine-arts.md` early in its run and then, as its LAST call,
    created `entities/u-s-commission-of-fine-arts.md` — two pages for one federal body.
    `_initialism_match` cannot see it: `U.S.` is not an initialism OF anything in the other
    name, it is a word added in front of it, so every check in `_resolve_page` answered NO
    PAGE and `create_file` obliged.

    **The remainder must be at least two words**, and that is the whole guard. Strip the
    qualifier from a one-word remainder and the matches are wrong far more often than
    right: "US Steel" is not "Steel", "US Open" is not "Open", "US Airways" is not
    "Airways", "US Bank" is not "Bank". At two words and up the shape is an institution's
    name — "Postal Service", "Commission of Fine Arts", "Department of Justice" — and the
    qualifier is a formality that prose adds and drops freely.

    Declares a match rather than suggesting one, like `_initialism_match`: the remainder
    has to match the other name **exactly** once normalized, so this cannot fold a parent
    into a subsidiary the way `_norm_title_key`'s suffix-dropping can.
    """
    ka, kb = _norm_name_key(a), _norm_name_key(b)
    if not ka or not kb or ka == kb:
        return False
    for long, short in ((ka, kb), (kb, ka)):
        for pref in _JURISDICTION_PREFIXES:
            head = _norm_name_key(pref)
            if not head or not long.startswith(head + " "):
                continue
            rest = long[len(head) + 1:].strip()
            if rest == short and len(short.split()) >= 2:
                return True
    return False


def _initialism_match(a: str, b: str) -> bool:
    """True when two names differ only by spelling out an initialism.

    "NYU Langone Health" and "New York University Langone Health"; "UN Security Council"
    and "United Nations Security Council". Every other word has to match exactly and both
    names have to be consumed completely, so this declares a match rather than suggesting
    one — unlike _norm_title_key, which drops legal suffixes and so cannot tell a holding
    company from its subsidiary.

    The initials must be a run of at least two consecutive words, which keeps it off
    ordinary abbreviation: "MS Word" does NOT match "Microsoft Word", because M,S are not
    the initials of "Microsoft", "Word".
    """
    A, B = _initialism_tokens(a), _initialism_tokens(b)
    if not A or not B or A == B:
        return False

    def walk(i: int, j: int, expanded: bool) -> bool:
        if i == len(A) and j == len(B):
            return expanded          # an exact match is not this function's business
        if i >= len(A) or j >= len(B):
            return False
        if A[i] == B[j] and walk(i + 1, j + 1, expanded):
            return True
        tok = A[i]
        if len(tok) >= 2 and j + len(tok) <= len(B) \
                and all(B[j + n][0] == tok[n] for n in range(len(tok))) \
                and walk(i + 1, j + len(tok), True):
            return True
        tok = B[j]
        if len(tok) >= 2 and i + len(tok) <= len(A) \
                and all(A[i + n][0] == tok[n] for n in range(len(tok))) \
                and walk(i + len(tok), j + 1, True):
            return True
        return False

    return walk(0, 0, False)


def _resolve_page(name: str, by_key: dict) -> str:
    """wiki-relative path of the page for `name`, or "" if there is none.

    Two ways a page can already exist, and both have to be checked or the tools contradict
    each other. By title, via the title/alias map. And by filename: create_file refuses on
    the path, so a page whose title: reads "Canada-U.S. Relations" still occupies
    concepts/canada-us-relations.md, and a title-only lookup would answer NO PAGE right
    before create_file answers "already exists". That happened, and cost an ingest four
    rounds bouncing between the two.
    """
    rel = by_key.get(name.lower())
    if rel:
        return rel
    slug = _slug_for(name)
    if slug:
        for sd in ("entities", "concepts", "synthesis"):
            if (WIKI_DIR / sd / f"{slug}.md").exists():
                return f"{sd}/{slug}.md"
    # Last resort: the same name written differently. Both of the checks above are exact —
    # on the string and on the filename it produces — so "A.I. Safety" misses a page
    # titled "AI Safety" at ai-safety.md on both counts.
    want = _norm_name_key(name)
    if want:
        for title, rel in by_key.items():
            if _norm_name_key(title) == want:
                return rel
    # And one name spelled out where the other is initialised. An ingest listed "New York
    # University Langone Health" in Step 3, created the page as "NYU Langone Health", and
    # every check above then said NO PAGE — so done() demanded it, lookup_titles confirmed
    # the demand ("this answer is exact... do not double-check it"), and the model created
    # a second page for the same hospital. Nothing in the loop was wrong on its own; they
    # were all wrong the same way, which is what made the duplicate inevitable.
    # Whether the first words are the same word or one is the other's initialism, they
    # start with the same letter — so this rejects ~96% of the map without calling the
    # matcher, and keeps a miss at the cost it had before this pass existed.
    _first = next((c for c in name.lower() if c.isalnum()), "")
    for title, rel in by_key.items():
        if _first and title[:1].isalnum() and title[:1] != _first:
            continue
        if _initialism_match(name, title):
            return rel
    # And one name carrying a leading national qualifier the other does not. NOT folded
    # into the loop above: that one is gated on a shared first letter, which is sound for
    # an initialism and wrong here — "U.S. Commission of Fine Arts" and "Commission of
    # Fine Arts" start with different letters by construction.
    for title, rel in by_key.items():
        if _jurisdiction_match(name, title):
            return rel
    return ""


def _norm_title_key(name: str) -> str:
    """Loose key for spotting that two titles probably name the same thing.

    Deliberately only used to *suggest* a match, never to declare one. It collapses the
    ways one organization gets written across sources — "Pacific Gas and Electric Company",
    "Pacific Gas & Electric Co.", "Pacific Gas & Electric", "Pacific Gas and Electric
    Company (PG&E)" — which otherwise each become their own page, since the exact lookup
    that decides create-vs-update sees four different strings.

    It is too aggressive to trust on its own: dropping the legal suffix also collapses
    "PG&E Corporation" into "PG&E", and a holding company and its operating subsidiary are
    genuinely separate pages. That call needs the model, so the result is offered as a
    question rather than applied as an answer.
    """
    s = name.lower()
    s = re.sub(r"\([^)]*\)", " ", s)          # "... Company (PG&E)" -> "... Company"
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    # Rejoin runs of single letters, so an acronym written with periods matches the same
    # acronym written without them: "U.S." became "u s" above, and has to end up as "us"
    # to match "US". Otherwise "Canada-U.S. Relations" and "Canada-US Relations" look like
    # unrelated names.
    s = re.sub(r"\b(?:[a-z] )+[a-z]\b", lambda m: m.group(0).replace(" ", ""), s)
    if s.startswith("the "):
        s = s[4:]
    parts = s.split()
    while len(parts) > 1 and parts[-1] in _LEGAL_SUFFIXES:
        parts.pop()
    return " ".join(parts)


#: Endings that look like a plural `s` and are not: "class"/"business" (ss),
#: "census"/"campus" (us), "analysis"/"crisis" (is), "Texas"/"atlas" (as), "chaos" (os).
#: Folding one of these invents a word, and an invented word is what a false pair is made
#: of. Checked BEFORE the -es rules, so "glasses" still folds to "glass" while "glass"
#: itself is left alone.
_NOT_PLURAL_ENDINGS = ("ss", "us", "is", "as", "os")

#: Shortest last word this will fold. "its", "gas" and "bus" have nothing to say.
_PLURAL_MIN_LEN = 4


def _singular_title_key(key: str) -> str:
    """`_norm_title_key`'s output with a plural folded off its LAST word.

    **A second, weaker key for the duplicate REPORT only** — deliberately not folded into
    `_norm_title_key`, which also feeds `lookup_titles`' SIMILAR suggestion at ingest time.
    Naive `-s` stripping turns "Texas" into "texa" and "Physics" into "physic", and a key
    that only ever asks a question can afford a bad guess where one steering a write
    cannot.

    **The safety argument is that a bad fold is invisible unless it collides.** This groups
    titles that ALREADY EXIST, and a group of one is never reported — so "United States"
    folding to "united state" costs nothing, because no page is called that. The fold is
    only ever seen when two real pages land on it, and then it is a question for a human.
    What remains is a genuine false pair where a plural is its own subject ("Customs" the
    agency against "Custom" the tradition, "Arms" against "Arm"), which is why the group is
    LABELLED `plural` rather than mixed in with the exact collisions: a report that cannot
    say which rule fired makes the reader trust the strong findings less.

    Only the LAST word is folded. The head noun of these titles is almost always final
    ("Tariffs", "Sanctions", "2026 Elections"), and folding every word multiplies the
    collisions without reaching more real pairs.
    """
    if not key:
        return key
    parts = key.split()
    last = parts[-1]
    if len(last) < _PLURAL_MIN_LEN or not last.endswith("s"):
        return key
    if last.endswith(_NOT_PLURAL_ENDINGS):
        return key
    if last.endswith("ies") and len(last) >= 5:
        last = last[:-3] + "y"              # policies -> policy
    elif last.endswith(("sses", "shes", "ches", "xes", "zes")):
        last = last[:-2]                    # taxes -> tax, churches -> church
    else:
        last = last[:-1]                    # tariffs -> tariff
    parts[-1] = last
    return " ".join(parts)


#: A year at the FRONT or the BACK of a title, with whatever punctuation joins it on.
#: Not a year in the middle: there it belongs to the name itself.
_LEADING_YEAR_RE = re.compile(r"^(?:1[89]|20)\d{2}\b[\s\-\u2013\u2014:,]*(.+)$")
_TRAILING_YEAR_RE = re.compile(r"^(.+?)[\s\-\u2013\u2014:,]*\b(?:1[89]|20)\d{2}$")


def _undated_title(title: str) -> str:
    """The title with a leading or trailing year stripped, or `""` if it carries none.

    **A year at the front or the back of a name is the instance marker**: "2026 Midterm
    Elections" is one midterm election, "Midterm Elections" is the thing in general. This
    is the pair `lookup_titles` has to put in front of the model — the wiki legitimately
    holds both, and nothing in the resolver or the duplicate report relates them, because
    they are two different subjects and must not be merged.

    A year in the MIDDLE is part of the name ("Treaty of 1818 Boundary Commission") and is
    left alone. The remainder must still carry a letter, or a bare "2026" would reduce to
    punctuation and key as the empty string, which matches every untitled thing.

    **It is a third key and deliberately not folded into `_norm_title_key`**, for
    `_singular_title_key`'s reason: that key also steers create-vs-update, and declaring
    "2026 Midterm Elections" and "Midterm Elections" the same name is exactly the merge
    this is written to prevent.
    """
    s = (title or "").strip()
    for rx in (_LEADING_YEAR_RE, _TRAILING_YEAR_RE):
        m = rx.match(s)
        if m:
            out = m.group(1).strip()
            if any(c.isalpha() for c in out):
                return out
    return ""


# ---------------------------------------------------------------------------
# How to reach a page you are about to write to — ONE answer, three callers
# ---------------------------------------------------------------------------
#
# Three replies give the agent this same piece of procedural advice: lookup_titles' UPDATE
# group (which create_file's worklist handback also goes through), done()'s refusal, and —
# on a different axis — the read_file outline. Each had its own copy of the reasoning, and
# the copies DID NOT AGREE. On a page over the read limit, lookup_titles said "go straight
# to update_section" while done()'s refusal said "read_section first", so which advice an
# ingest followed depended on which reply it happened to be reading. That is not a style
# problem: an agent told two things does one of them at random, and the round it spends is
# real either way.
#
# They are consolidated here, resolved in favour of read_section. The round counts are
# equal — update_section-refused-then-resend is two rounds, read_section-then-update_section
# is two rounds — so composition is the tiebreak, and it is the same tiebreak that already
# decided the short-page case: write ONCE with the text in front of you, rather than
# composing blind and then re-deciding while holding a draft aimed at the section you
# guessed. lookup_titles now lists the page's section names, which is what makes a direct
# read_section possible at all; the advice it carried predates that.
#
# The read_file outline is deliberately NOT folded in. It answers a different question —
# per-section edit versus whole-page rewrite, keyed on the output budget rather than the
# read limit — and merging two different decisions into one helper is how a shared answer
# starts being wrong for one of its callers.
_ROUTE_READ, _ROUTE_WHOLE, _ROUTE_SECTION = "read", "whole", "section"

_ROUTE_PHRASES = {
    _ROUTE_READ:    ("already read in full this session — call update_section directly, "
                     "do NOT read it again"),
    _ROUTE_WHOLE:   "reads whole — read_file first, then update_section",
    # The phrase sits on every row, so it stays short and the legend carries the argument.
    # The signature is spelled out there, not fifteen times here.
    _ROUTE_SECTION: "too large to read whole — read_section it, then update_section",
}

# The legend, for a reply that lists several pages. Quoted from the per-page phrases
# themselves — the text before the dash, which is the marker a reader actually sees on a row
# — so a route cannot be named on a row and missing from the legend explaining the rows.
def _route_head(key: str) -> str:
    return _ROUTE_PHRASES[key].split("—")[0].strip()


# One word per route, for a log line. Deliberately the tool name rather than the marker,
# because the question a log reader has is "which call should it have made".
_ROUTE_LABELS = {_ROUTE_WHOLE: "read_file", _ROUTE_SECTION: "read_section",
                 _ROUTE_READ: "already-read"}


ROUTE_LEGEND = (
    f"  * '{_route_head(_ROUTE_WHOLE)}' — call read_file on it FIRST. It costs no extra round and you "
    f"then write once, knowing what every section already says, instead of guessing a "
    f"section and being handed the page back after you have written for the wrong one.\n"
    f"  * '{_route_head(_ROUTE_SECTION)}' — read_file would return only an outline. Call "
    f"read_section for the section you mean (the names are listed below) and write once "
    f"with its text in front of you.\n"
    f"  * '{_route_head(_ROUTE_READ)}' — you are holding the page. Call "
    f"update_section; reading it again spends a round on text you already have."
)


def _page_size(rel: str) -> int:
    """Chars of `rel` as the read limit counts them, or 0 if it cannot be read."""
    try:
        return len(_strip_system_fm_fields(
            (WIKI_DIR / rel).read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return 0


def _write_route(rel: str, size: int = -1) -> tuple:
    """(route key, phrase) — how this session should reach `rel` in order to write to it.

    Coverage is read from the session context, so a page this ingest has already read in
    full is never told to read it again. `_page_shape` lacked that case and lookup_titles
    therefore sent the agent back to a page it was holding; done()'s refusal had it, which
    is how the divergence was found.
    """
    if size < 0:
        size = _page_size(rel)
    if size and _ctx()._session_read_coverage.get(rel, 0) >= size:
        key = _ROUTE_READ
    elif size and size <= _WIKI_READ_LIMIT:
        key = _ROUTE_WHOLE
    else:
        key = _ROUTE_SECTION
    # Record it, because every caller of this is HANDING the route to the model, and the
    # log otherwise cannot say whether the advice was taken. Asked how we knew a page was
    # too large to read whole, the honest answer was that we did not — the tool result is
    # truncated in the log, so the route was invisible and the only evidence was the call
    # the model then made, which is circular: a model ignoring the route leaves a log that
    # looks the same as one obeying it. `_note_route_taken` closes that.
    _ctx()._routes_given[rel] = (key, size)
    return key, _ROUTE_PHRASES[key]


def _note_route_taken(rel: str, tool: str) -> None:
    """Log when a read tool is not the one the page's route named.

    Not a guard — nothing is refused, and a deviation is often harmless (the model may be
    doing something the route did not anticipate). It is instrumentation: the routing
    advice is spread across three replies and has gone stale twice, and the only way to
    notice that from a production log is to see it being ignored.
    """
    given = _ctx()._routes_given.get(rel)
    if not given:
        return                                 # never routed — nothing to compare against
    key, size = given
    want = {_ROUTE_WHOLE: "read_file", _ROUTE_SECTION: "read_section",
            _ROUTE_READ: "neither"}[key]
    if want == tool:
        return
    log.warning("route not taken: %s is %d chars, routed to %s, but %s was called",
                rel, size, want, tool)


def _page_shape(rel: str, limit: int = 14) -> str:
    """" — sections: A, B, C" for an existing page, or "" if it has none worth naming.

    Told only that wiki/entities/gavin-newsom.md EXISTS, the agent composes Overview
    content and calls update_section('Overview'). It learns the page has twenty sections
    only from the read-before-write refusal — AFTER the material is written, when the
    cheapest move is to resend what it already has. An observed ingest did that on all 58
    of its pages: guess Overview, get refused, resend Overview.

    The section list was already in that refusal (852e5cb) and it is not enough, because a
    list that arrives after the decision cannot change the decision. This puts the page's
    shape where the choice is actually made — while the agent is still deciding what to
    write and where.

    Names only, and deliberately no content: nothing here may credit read coverage, or the
    guard that protects the page's existing text stops firing.
    """
    try:
        text = (WIKI_DIR / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # No Sources filter here: _page_section_names already excludes it (and the page's own
    # H1). A second copy of that rule was dead code — mutate.py reported it MISSED, which
    # is what a redundant "guard" looks like — and two places deciding what counts as a
    # section is exactly how they come to disagree.
    # How to reach the page, from the one place that decides that — see _write_route. The
    # agent cannot work this out from a section list, and the choice is made HERE, while it
    # is still deciding what to write and where.
    _full = len(_strip_system_fm_fields(text))
    _route = _write_route(rel, _full)[1]
    _size = f" [{_full // 1000}KB, {_route}]" if _full >= 1000 else f" [{_route}]"
    names = [n for _lvl, n in _page_section_names(text, _fm_title(text))]
    if not names:
        return _size
    shown = names[:limit]
    more = f", +{len(names) - len(shown)} more" if len(names) > len(shown) else ""
    return f"{_size} sections: {', '.join(shown)}{more}"


def _lookup_titles(args: dict) -> str:
    """Batch existence check: map each supplied name to its wiki page, if any.

    Replaces both the injected wiki index and per-entity search_wiki calls for the
    question "does a page for X already exist?" — one round-trip for every name.
    """
    names = args.get("names", [])
    if isinstance(names, str):
        # Tolerate a comma-separated string; models often send one despite the schema.
        names = [n.strip() for n in names.split(",")]
    names = [str(n).strip() for n in names if str(n).strip()]
    if not names:
        return "Error: names is required (a list of entity/concept names to look up)."

    title_map = _build_title_map()
    by_key = {t.lower(): rel for t, rel in title_map}

    # Index of loosely-normalized titles, for catching a name that already has a page under
    # a different spelling. Exact lookup alone silently produced five pages for one utility.
    by_norm: dict = {}
    by_undated: dict = {}
    for t, rel in title_map:
        by_norm.setdefault(_norm_title_key(t), []).append((t, rel))
        # Titles that carry a YEAR, keyed by what they say without it — see `_dated_note`.
        # One pass, not two: this runs over every title in the wiki, and `_undated_title`
        # is a regex match against a short string where `_norm_title_key` (paid only for
        # the few titles that carry a year) is several substitutions.
        _u = _undated_title(t)
        if _u:
            by_undated.setdefault(_norm_title_key(_u), []).append((t, rel))

    def _dated_note(n: str, rel: str) -> str:
        """The wiki's dated or undated sibling of this name, if it holds one.

        A wiki holding both "Midterm Elections" and "2026 Midterm Elections" is CORRECT —
        one is the subject, the other an instance of it — and nothing else relates the
        two: `_resolve_page` routes each exact name to its own page and
        `duplicate_page_groups` does not group them, both deliberately, because merging
        them would be wrong. So this row is the only place the pair can be put in front of
        the model, and it is the right place: it is where the model decides where to
        write, which is the decision the pair bears on.

        **A report, never a refusal**, the shape `append_section`'s duplicate-name note
        already has: which of the two a paragraph belongs to is a judgement about the
        material, so there is no move to name and a guard would have no escape hatch.

        Both directions, because both arrive: a source list naming the general subject
        while the event has its own page, and one naming the event while the general page
        is where a definition belongs. The row's own page is excluded, or every dated page
        would report itself.
        """
        sibs = [(t, r) for t, r in by_undated.get(_norm_title_key(n), []) if r != rel]
        _u = _undated_title(n)
        if _u:
            sibs += [(t, r) for t, r in by_norm.get(_norm_title_key(_u), [])
                     if r != rel and (t, r) not in sibs]
        if not sibs:
            return ""
        alts = "; ".join(f'"{t}" at wiki/{r}' for t, r in sibs[:3])
        return f"\n      ALSO EXISTS, dated: {alts}"

    found, missing, near, dated, retired, _routed = [], [], False, False, [], []
    for n in names:
        rel = _resolve_page(n, by_key)
        if rel and _is_deprecated(rel):
            # Neither group fits: "update it" is wrong because the page is retired, and
            # "create it" is wrong because create_file refuses on a path that exists.
            retired.append(f"  - {n} → wiki/{rel}")
            continue
        if rel:
            note = ""
            if not by_key.get(n.lower()):
                # Matched by filename, not title — say so, or the model reads EXISTS,
                # opens the page, finds a different name at the top, and concludes the
                # lookup was wrong about which page this is.
                note = (" (found by filename or by normalizing the name — the page's "
                        "title: is written differently. Update this page; do not make a second one)")
            _dn = _dated_note(n, rel)
            dated = dated or bool(_dn)
            found.append(f"  - {n} → wiki/{rel}{note}{_page_shape(rel)}{_dn}")
            _routed.append(rel)
            continue
        _dn = _dated_note(n, "")
        dated = dated or bool(_dn)
        cands = [(t, r) for t, r in by_norm.get(_norm_title_key(n), [])
                 if t.lower() != n.lower()]
        if cands:
            near = True
            alts = "; ".join(f'"{t}" at wiki/{r}' for t, r in cands[:3])
            missing.append(f"  - {n}  (nothing under this exact name. SIMILAR: {alts}){_dn}")
        else:
            missing.append(f"  - {n}{_dn}")

    # Presented as two labelled worklists rather than one annotated list. Both kinds of
    # answer used to be the same shape — "- Name → EXISTS at ..." beside "- Name → NO
    # PAGE" — with the legend explaining them at the bottom, twenty-odd lines below the
    # first name. An agent working down that wall called create_file on a page it had been
    # told two rounds earlier already existed. Saying what to DO at the head of each group,
    # and forbidding create_file inside the group where it is wrong, puts the instruction
    # where the names are.
    # Say in the LOG which routes went out, because the tool result is truncated there and
    # the routes are the part that gets cut. Without this the only way to tell whether a
    # page was routed to read_section is to watch what the model did next, which proves
    # nothing — that is the same call a model ignoring the route would make.
    if found:
        _counts = {}
        for _rel in _routed:
            _k = _ctx()._routes_given.get(_rel, ("?", 0))[0]
            _counts[_k] = _counts.get(_k, 0) + 1
        log.info("lookup_titles: %d found, routes — %s", len(found),
                 ", ".join(f"{_ROUTE_LABELS.get(k, k)}: {n}"
                           for k, n in sorted(_counts.items())) or "none")

    lines = [f"Looked up {len(names)} name(s) against {len(by_key)} wiki page titles and aliases."]
    if found:
        # The per-page routes and this legend both come from _write_route / ROUTE_LEGEND.
        # They used to be written out here, and the wording drifted from done()'s copy of
        # the same advice until the two contradicted each other on a large page.
        lines += ["", f"UPDATE ({len(found)}) — these already have a page. Do NOT call "
                      f"create_file for any of them.\n"
                      f"Each one says how to read it and what sections it already has.\n"
                      f"{ROUTE_LEGEND}\n"
                      f"**Put your material in the section it actually belongs to.** "
                      f"Overview is a summary of the page, not the place everything goes; "
                      f"a page with a section for this subject already has its answer:"]
        lines += found
    if missing:
        lines += ["", f"CREATE ({len(missing)}) — these have no page. Call create_file for "
                      f"each one. Do NOT call read_file on them first: there is no file "
                      f"there to read, and the read-before-write rule applies only to "
                      f"pages that already exist:"]
        lines += missing
    if retired:
        lines += ["", f"RETIRED ({len(retired)}) — these pages are marked deprecated. Do "
                      f"NOT update them and do NOT create a replacement: the path is "
                      f"taken, so create_file would refuse. Leave them alone and carry on:"]
        lines += retired
    lines += ["", "This answer is exact and covers aliases — do not call search_wiki to "
                  "double-check it."]
    if dated:
        lines.append("")
        lines.append(
            "ALSO EXISTS, dated means the wiki holds BOTH a general page and a page for a "
            "dated instance of it — \"Midterm Elections\" and \"2026 Midterm Elections\". "
            "These are two subjects, not a duplicate: do NOT merge them and do not treat "
            "one as a misspelling of the other. Decide which your material is about, and "
            "it is usually the dated one:\n"
            "  - What happened, when, and what followed from it → the DATED page.\n"
            "  - What the thing is in general, how it works, why it exists → the general "
            "page.\n"
            "The name on the source's list is not the answer: a source writing \"midterm "
            "elections\" about the 2026 results is still reporting the 2026 event."
        )
    if near:
        lines.append("")
        lines.append(
            "SIMILAR means a page already exists under a different spelling of the same "
            "name — a different legal suffix, '&' against 'and', a parenthetical. Decide "
            "which it is:\n"
            "  - Same thing → use the EXISTING page. Update it under the title it already "
            "has; do NOT create a second page. One organization gets one page no matter how "
            "many ways sources spell it.\n"
            "  - Genuinely different → create the new page. A parent holding company and "
            "its operating subsidiary are separate entities that happen to look alike here."
        )
    return "\n".join(lines)


_partial = __import__("functools").partial


# ---------------------------------------------------------------------------
# Reading this wiki's names out of somebody else's text
# ---------------------------------------------------------------------------

#: How much of a submitted text is scanned. An email thread can run to megabytes and the
#: interesting part is never at the end; scanning all of it would put an unbounded
#: CPU-bound loop behind an unauthenticated-by-session route.
_LOOKUP_TEXT_LIMIT = 16_000
_LOOKUP_DEFAULT_LIMIT = 25
#: A ceiling on how many titles are CONFIRMED with the real regex. The token prefilter
#: normally leaves tens of candidates for a short text, so this only bites on a text that
#: defeats it; it is reported rather than silently applied.
_LOOKUP_MAX_CANDIDATES = 3_000

#: Canonical form for the cheap phrase gate below. DERIVED from `_FLEX_GROUPS` rather than
#: listed, so the next character family added to the matcher is covered here with no code —
#: the same reason `_FLEX_FAMILIES` is generated.
_LOOKUP_CANON_MAP = {ord(ch): g[0] for g in _FLEX_GROUPS for ch in g}
#: A comma inside a title is optional in the text, so it comes off BOTH sides. Dropping it
#: from the text is the direction `_FLEX_CHARS[","]` deliberately refuses — "Smith,
#: Johnson" must not match a title "Smith Johnson" — and it is sound HERE and only here
#: because this is a gate: a false positive is handed to the real regex, which refuses it.
#: Only a false NEGATIVE could lose a match, and dropping the comma cannot cause one.
_LOOKUP_CANON_MAP[ord(",")] = None
_lookup_canon_cache: dict = {}


def _lookup_canon(s: str) -> str:
    r"""Fold a string to the form the phrase gate compares.

    Whitespace is collapsed because `_title_alts` joins a title's words with `\s+`, so a
    name may span a line break — and an email is hard-wrapped, which is exactly the text
    this gate runs on. Without the collapse a gate looking for "donald trump" rejects a
    line ending in "Donald" and the match is lost silently.
    """
    import re
    return re.sub(r"\s+", " ",
                  _fold_diacritics(s).lower().translate(_LOOKUP_CANON_MAP))



def lookup_text(text: str, limit: int = _LOOKUP_DEFAULT_LIMIT) -> dict:
    """Which pages of this wiki does an arbitrary piece of text mention?

    Asked for as the interesting half of a Gmail sidebar: *"what do I already know about
    the things in this email?"* Nothing else here answers that. `search_wiki` takes a query
    somebody composed; this takes prose nobody wrote for the wiki — an email, a message, a
    draft — and reports which pages it is ALREADY about.

    **It reuses the autolinker's matching rather than reimplementing it, and that is the
    whole design.** The one rule this file repeats more than any other is that two readers
    of one thing drift: the lookup-list sections were read three ways and a lowercase list
    was invisible to all of them, `_norm_heading` exists because two readers disagreed
    about what a heading IS. "Does this name appear in this prose" is precisely the
    question `_build_title_regex` answers, so it is asked there:

    - The title map is the autolinker's own, sorted longest-first, so "Donald Trump" wins
      over "Trump" for the same reason a link does.
    - Aliases match, because they are in that map.
    - `_esc_flex` comes free, so a curly apostrophe, an accented letter and an optional
      comma all match exactly as they do when a link is written.
    - **Group 1 comes free, and it matters more here than anywhere.** A mail body is full
      of tracking URLs, and `_BARE_URL` consumes them before the title group is tried — so
      a page called "Meta" is not reported because a link contained `/meta/`. A
      hand-written matcher would have had that bug, and it is the same bug
      `_MANGLED_URL_RE` exists to clean up after.

    Three things are excluded, each for a reason the wiki already records:

    - **`no_autolink` pages.** That flag means the title is also a common word and bleeds
      onto ordinary prose. A lookup over an email is the bleeding problem in its purest
      form, so the flag that declares it is honoured. (It stays in the map for
      `lookup_titles`, which needs it to prevent duplicate pages — a different consumer
      with the opposite need.)
    - **`deprecated` pages**, which `_build_title_map` already leaves out.
    - **A single-word title matched in lowercase.** `bleeding_titles.py`'s finding is that
      the wiki reports on itself: a proper noun is written capitalised and a common noun is
      not. "we need more power" must not return the Power page, while "Trump said" must
      return Trump. A multi-word title needs no such test — "donald trump" in a hurried
      email is unambiguous, and requiring a capital there would lose real matches.

      *Stated limit:* a single-word title at the start of a sentence, or alone on a
      headline line, is capitalised by position rather than by nature, so "Power outages
      again" still matches. Narrowing that to mid-sentence capitals only, which is what
      `bleeding_titles.py` does over a whole wiki, would drop a newsletter's headlines —
      the commonest thing anybody will paste in here.

    **The blurb is content, and that is the one thing this route exposes.** Titles, paths
    and one descriptive line per match, via `first_desc_line` — the same line the index
    and the hovercards show, hoisted for exactly this reason so three views cannot
    describe a page three ways. It never returns a page's body. That is what makes a
    narrow credential for it worth having: the answer is *which* pages are relevant, not
    what they say.

    Results are ordered by how often the text names a page, because the thing mentioned
    five times is what the text is about, with the longer name breaking a tie.
    """
    import re
    out = {"matches": [], "titles_checked": 0, "candidates": 0,
           "text_chars": len(text or ""), "text_truncated": False,
           "candidates_capped": False}
    text = text or ""
    if len(text) > _LOOKUP_TEXT_LIMIT:
        text = text[:_LOOKUP_TEXT_LIMIT]
        out["text_truncated"] = True
    if not text.strip():
        return out

    title_map = _build_title_map()
    out["titles_checked"] = len(title_map)
    # The autolinker's body prefilter, one text instead of one page: a title whose \w+
    # tokens are not all present cannot match, and the set test is far cheaper than
    # compiling its pattern. Folded on both sides, or a title probing for `peter` is
    # rejected by a text spelling the name `Peter` — the trap this file records twice.
    body_tokens = set(re.findall(r"\w+", _fold_diacritics(text).lower()))
    canon_text = _lookup_canon(text)

    hits: dict = {}
    for title, rel in title_map:
        if title.lower() in _no_autolink_titles:
            continue
        needed = _title_tokens_cache.get(title)
        if needed is None:
            needed = frozenset(re.findall(r"\w+", _fold_diacritics(title).lower()))
            _title_tokens_cache[title] = needed
        if needed and not needed <= body_tokens:
            continue
        # **The phrase gate, and without it this endpoint is unusable.** Measured on a
        # single-vocabulary fixture — titles and prose from one word list, which is the
        # only fixture that reaches this code — a 300-word email left 1,411 of 1,411
        # titles surviving the token prefilter, because a short text of shared vocabulary
        # contains every token there is. Compiling a pattern per survivor cost **15s at
        # 2,000 pages and 50s at 8,000**: `_title_alts` emits an alternative per contiguous
        # word sub-span, so compilation is superlinear in the name's word count, and this
        # file already records the same cost arriving from the other direction on small
        # wiki pages.
        #
        # The token prefilter is the autolinker's BODY filter, and its weakness is exactly
        # a short text; `_autolink`'s answer is a per-LINE gate, which has no meaning here.
        # So the gate is the phrase itself: a title cannot match unless its words appear
        # **in order** in the text, and on the canonical form that is a substring test with
        # no regex at all. The real pattern then decides, so the gate only has to avoid
        # false negatives.
        #
        # *Stated limit:* the canonical form carries no markdown, so a title one of whose
        # words is already a link in the submitted text is not found. This route reads
        # prose nobody wrote for the wiki, where that cannot arise; `_title_upgrade_re` is
        # what handles it on a wiki page, and it is not this tool's job.
        ct = _lookup_canon_cache.get(title)
        if ct is None:
            ct = _lookup_canon_cache[title] = _lookup_canon(title)
        if ct and ct not in canon_text:
            continue
        out["candidates"] += 1
        if out["candidates"] > _LOOKUP_MAX_CANDIDATES:
            out["candidates_capped"] = True
            break
        one_word = len(needed) == 1
        spans = []
        for m in _build_title_regex(title).finditer(text):
            # Group 2 is the title; group 1 is an existing link, a bare URL, a path or a
            # code span, and a match there is deliberately not a mention.
            hit = m.group(2)
            if not hit:
                continue
            if one_word and not hit[:1].isupper():
                continue
            spans.append(m.span(2))
        if not spans:
            continue
        cur = hits.get(rel)
        if cur is None:
            # The map is longest-first, so the first name to match a page is its longest.
            hits[rel] = {"path": rel, "matched": title, "names": [title],
                         "spans": spans}
        else:
            cur["names"].append(title)
            cur["spans"].extend(spans)

    # **A page's count is its distinct MENTIONS, not the sum of its names' matches.**
    # Two names for one page nest — "Donald Trump" contains the alias "Trump" — so summing
    # per-name counts reported three mentions for a text that names the page twice, and
    # the count then decides the order. A span wholly inside another span of the same page
    # is the same mention found again under a shorter name, which is the autolinker's own
    # longest-first reasoning applied to counting instead of to linking.
    for h in hits.values():
        keep = sorted(set(h.pop("spans")), key=lambda sp: (sp[0], -sp[1]))
        h["count"] = sum(1 for i, (a, b) in enumerate(keep)
                         if not any(c <= a and b <= d for c, d in keep[:i]))
    ranked = sorted(hits.values(),
                    key=lambda h: (-h["count"], -len(h["matched"]), h["path"]))
    for h in ranked[:max(0, int(limit or 0))]:
        p = WIKI_DIR / h["path"]
        title, blurb = h["matched"], ""
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
            t, _a, _n, _d = _parse_title_fields(body)
            title = t or title
            blurb = first_desc_line(body)
        except OSError:
            pass
        h.update({"title": title, "blurb": blurb,
                  "type": _DIR_PAGE_TYPE.get(Path(h["path"]).parts[0], ""),
                  "url": "/wiki/" + h["path"].replace("\\", "/")})
        out["matches"].append(h)
    out["matches_total"] = len(ranked)
    return out


def _autolink(args: dict) -> str:
    """Replace all bare occurrences of each other wiki page title with a markdown link."""
    import re

    target_str = args.get("path", "")
    target_p   = REPO_ROOT / target_str
    if not target_p.exists():
        return f"Error: not found: {target_str}"
    try:
        target_p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return "Error: autolink only works on wiki/ pages."
    _t0_autolink = time.time()

    # Build (or reuse) the cached title map.  The cache stores wiki-root-relative
    # paths; we convert to target-relative below.  Invalidated by _atomic_write.
    _build_title_map()

    # Convert cached wiki-relative paths to paths relative to this target file.
    prefix = "../" * len(target_p.parent.relative_to(WIKI_DIR).parts)
    title_map = [
        (title, prefix + wiki_rel)
        for title, wiki_rel in _title_map_cache
        if WIKI_DIR / wiki_rel != target_p and title.lower() not in _no_autolink_titles
    ]

    if not title_map:
        return "No other wiki pages found to link."

    content  = target_p.read_text(encoding="utf-8", errors="replace")
    fm_match = re.match(r"^(---\s*\n.*?\n---\s*\n)", content, re.DOTALL)
    frontmatter, body = (fm_match.group(1), content[len(fm_match.group(1)):]) if fm_match else ("", content)

    # Split the body into lines ONCE. This loop used to re-split and re-join the entire
    # body for every title in the map — 6,866 splits and joins of the whole page to apply
    # 6,866 regexes, nearly all of which could not match anything.
    # Heal URLs an earlier run mangled, before anything else looks at the text. Group 1
    # protects complete links, so once a link is sitting inside a URL nothing in the loop
    # below will ever take it out again — prevention alone leaves every page that already
    # has one broken forever. Runs on every autolink and every relink, so the wiki heals
    # itself without a separate pass.
    # Flatten, do not try to pick the "real" target out of the wreckage. Tried that: on a
    # path with TWO titles injected — "../sources/[backgammon](…)-[wikipedia](…).md" —
    # flattening rebuilds "../sources/backgammon-wikipedia.md" exactly, because each
    # display text is the path fragment it replaced. Taking the innermost .md path instead
    # returned "../concepts/wikipedia.md", which is a different page. The test from the
    # day that shipped caught it.
    def _heal_mangled(m):
        """Recover the text a link was injected into.

        In a URL the display text IS the path segment it replaced, so flattening rebuilds
        it character for character: "https://example.com/[meta](…)/page" is restored by
        unwrapping, and a path with two titles injected,
        "../sources/[backgammon](…)-[wikipedia](…).md", rebuilds as
        "../sources/backgammon-wikipedia.md".

        A path can also NEST, because the mangling applies to its own output:

            X0   = ../sources/backgammon-wikipedia.md
            Xk+1 = ../sources/[backgammon](Xk)-[wikipedia](../concepts/wikipedia.md).md

        and one real page reached twenty-eight layers. Flattening cannot undo that at any
        depth — each layer appends a real "-wikipedia.md", so unwinding leaves a tail of
        them. The original path is still in there though, innermost, and it is the FIRST
        complete path the scan meets: every outer "../sources/" is immediately followed by
        "[", so only the innermost one matches a path pattern at all. Taking the LAST
        match instead returns "../concepts/wikipedia.md" — a different page — which is the
        version that shipped for an hour and was caught by the two-title test.
        """
        run = m.group(0)
        if re.match(r"(?:https?|ftp)://", run):
            return _MD_LINK_RE.sub(r"\1", run)
        inner = re.search(r"(?:\.{1,2}/)+[\w.\-/]+\.md", run)
        return inner.group(0) if inner else _MD_LINK_RE.sub(r"\1", run)

    body, _healed = _MANGLED_URL_RE.subn(_heal_mangled, body)
    if _healed:
        log.info("autolink: %s — unwrapped %d link(s) written inside a URL",
                 target_str, _healed)

    # Before anything else reads the text, for the same reason as the line above: group 1
    # would otherwise protect the damage forever.
    body, _code_healed = _unlink_in_code(body)
    if _code_healed:
        log.info("autolink: %s — unlinked %d link(s) written inside code",
                 target_str, _code_healed)

    lines = body.split("\n")
    # Kept in step with `lines` on every substitution. The upgrade pass needs a per-line
    # case-insensitive probe, and lowercasing each line once per title is O(titles x
    # lines) — the same shape of cost the token prefilter exists to avoid.
    # Lowered AND diacritic-folded, because this is what the per-line probe below
    # searches. A title "Péter Magyar" probes for its longest token, and a line
    # spelling the name "Peter Magyar" would not contain it — so the line is rejected
    # before the flexible pattern can match it, and the whole accent fix does nothing.
    # Exactly the trap the `noah's` probe comment already names, one alphabet along.
    # Only ever used for substring tests, never for positions: folding can change a
    # string's LENGTH (ß→ss), so an offset into it would not map back.
    lines_lower = [_fold_diacritics(ln).lower() for ln in lines]
    # The same \w+ token set as `body_tokens`, one level down — and the single biggest
    # saving in this loop, because the BODY prefilter stops helping exactly when it
    # matters. A wiki about one subject has ~20,000 titles drawn from one vocabulary, so
    # a page about the Justice Department shares "department", "justice", "united",
    # "states" with thousands of them: measured on a 20,000-title single-domain fixture,
    # 17,696 titles (88%) survived the body prefilter and the longest-token probe then
    # admitted 2,194,141 of 5,308,800 (title, line) pairs — a combined.sub over the line
    # for 41% of every pair in the page, nearly all of which cannot match.
    #
    # **A title match cannot span a line break**, so "every token of the title appears in
    # THIS line" is a valid necessary condition — the identical argument the body
    # prefilter already rests on, applied per line. It admits 282,632 pairs (5.3%),
    # avoiding 87% of today's regex invocations, and the gate itself is 5x cheaper than
    # the substring probe it replaces (0.40s against 2.06s) because a frozenset subset
    # test beats scanning a 400-character line for a word.
    #
    # Built once per page rather than per title, for the reason `lines_lower` is: per
    # title it would be O(titles x lines) again, which is the cost being removed. Kept in
    # step with `lines` at every substitution site, like `lines_lower`.
    lines_tokens = [frozenset(re.findall(r"\w+", s)) for s in lines_lower]
    is_heading = [bool(re.match(r"^#{1,6}\s", ln)) for ln in lines]
    # A fenced code block is not prose, and linking inside it corrupts the code.
    #
    # Reported as `container.exe` coming out as `[container](../concepts/container.md).exe`
    # inside backticks. Reproducing it found the inline case was the mild one: a page about
    # software carries shell commands, and `docker run --rm python:3` in a ```sh block came
    # out with TWO links in it. That is not a cosmetic fault — the reader copies that line
    # into a terminal. Nothing protected any of it: headings, existing links, bare URLs and
    # bare paths were all covered, and code was not.
    #
    # Line-ranged, like is_heading, because a fence spans lines. Both ``` and ~~~, three or
    # more marks, and a fence closes only on the SAME character — a ~~~ inside a ``` block
    # is content, and treating it as a close would resume linking inside the block.
    is_fenced, _fence = [], ""
    for ln in lines:
        m = re.match(r"^\s{0,3}(`{3,}|~{3,})", ln)
        if _fence:
            is_fenced.append(True)               # the closing line is still the block
            if m and m.group(1)[0] == _fence[0] and len(m.group(1)) >= len(_fence):
                _fence = ""
        elif m:
            _fence = m.group(1)
            is_fenced.append(True)
        else:
            is_fenced.append(False)
    # A `#` inside a fence is a shell comment, not a heading — and counting it as one
    # advanced the section ordinal, so the once-per-section budget reset mid-section and
    # the rest of the section could link a title again. Same reasoning as demote_stray_h1s
    # skipping fenced blocks.
    is_heading = [h and not f for h, f in zip(is_heading, is_fenced)]
    # A list row or table row always links, however many times the title has appeared
    # already. This is Wikipedia's own carve-out from "link once" (MOS:REPEATLINK relinks
    # in infoboxes, tables, captions, footnotes and lists) and it is load-bearing here: a
    # source page's ## Entities and ## Concepts are bullet lists of names, and a Timeline
    # is a list of dated entries. Those are lookup tables, read out of order, and a row
    # whose link was spent higher up the page is a dead row.
    def _is_lookup_row(ln: str) -> bool:
        """A list row the reader arrives at out of order, so it always links.

        Not every bullet is one. "## Entities" and "## Concepts" rows are names, a
        Timeline row is a dated entry, a table row is a cell — those are lookup tables,
        and a row whose link was spent in a paragraph above it is a dead row.

        "## Claims" is a bulleted list of full sentences, which is prose that happens to
        carry hyphens: it is read top to bottom like any paragraph, and linking California
        in all nine claims is the repetition the once-per-section rule exists to stop.
        Length is the honest discriminator between a name and a sentence — a title is
        rarely over sixty characters and a claim rarely under. Timeline rows are exempted
        explicitly, since a dated entry is a lookup row however long it runs.
        """
        if not re.match(r"^\s*(?:[-*+]\s|\d+[.)]\s|\|)", ln):
            return False
        if re.match(r"^\s*\|", ln) or _TL_BULLET_RE.match(ln.strip()):
            return True
        return len(_MD_LINK_RE.sub(r"\1", re.sub(r"^\s*(?:[-*+]|\d+[.)])\s*", "", ln))) <= 60

    is_listish = [_is_lookup_row(ln) for ln in lines]

    # Which titles could possibly appear here at all. A title matches only if every one of
    # its words appears literally in the body — bare, or as the display text of a linked
    # sub-span, since _title_alts still spells the span's words out. So a title needing a
    # word the page does not contain cannot match, and running its regex is pure waste.
    # Comparing \w+ tokens rather than the raw words keeps this conservative: "PG&E"
    # contributes {pg, e}, which over-includes on odd punctuation and never under-includes.
    #
    # Computed once from the body as it starts, and deliberately never refreshed.
    # Substitutions now REMOVE link syntax as well as adding it — a repeat mention in
    # prose gets unwrapped — so this set can go stale. It stays correct anyway, in the one
    # direction that matters: unwrapping drops the URL's words and keeps the display
    # text's, so the set only ever over-includes, and over-including costs a wasted regex
    # while under-including would silently skip a title that should have linked.
    #
    # Unwrapping can expose text that group 1 used to shield from group 2, so a later
    # title in the map may match where it previously could not. That is a better result,
    # not a worse one, and it stays deterministic because _build_title_map() is sorted —
    # but it does mean this loop is order-dependent, so the map's order is load-bearing.
    # Folded for the same reason as lines_lower: this set is compared against the
    # title's own tokens, so both sides have to spell an accented name the same way.
    body_tokens = set(re.findall(r"\w+", _fold_diacritics(body).lower()))

    linked = 0
    # Scoped to this call, not to the process: a long-running server autolinks thousands
    # of pages and the key carries each page's own ../ prefix, so a module-level cache
    # would grow without bound for no reuse.
    _resolve_memo: dict = {}

    # The once-per-section budget belongs to the PAGE, not to the name used for it.
    # It used to be a fresh `_seen` cell per title, and every alias is a separate entry in
    # the title map — so donald-trump.md got one first mention as "Donald Trump" and
    # another as "Trump", and a paragraph came out carrying both:
    #
    #   President [Donald Trump](../entities/donald-trump.md)'s brand is deteriorating.
    #   Anderson contends that [Trump](../entities/donald-trump.md) and the party ...
    #
    # Two links to one page in one section's prose, which is exactly the repetition the
    # rule exists to stop; the reader does not care which of the page's names was used.
    # Keyed by (target page, section ordinal) and shared across every pass, so whichever
    # name gets there first spends the section's mention and the rest go bare.
    #
    # It fixes the unlinking half for free. A repeat already on disk is met by the pass
    # for the name it was written under — the alias's own pass, whose token test matches
    # it — and that pass now sees the mention as already spent, so it strips the link.
    #
    # The title map is sorted longest-first, so where both a title and its alias appear
    # the LONGER name wins the mention and the better display text. One wrinkle worth
    # knowing: if the alias appears earlier in the section than the full name, the link
    # lands on the later, fuller mention rather than the first one. Wikipedia would link
    # the first. Correcting that means walking the section by position rather than by
    # title, which is a different loop; the section still gets exactly one link either way.
    _linked_here: set = set()
    # A link CREATED by one title's pass, as (page, line index) — and the staging set that
    # keeps it from being consumed within the pass that made it.
    #
    # **Two names for one page used to unlink each other and leave NOTHING.** The pass that
    # writes a link marks the mention spent, and a later pass for another name of the same
    # page then meets that link at group 1, reads "mention already spent", and strips it as
    # a repeat. Latent for as long as the repeat rule has existed — it needs two names
    # whose \w+ tokens are EQUAL, which an alias rarely is — and diacritic folding made
    # "Péter Magyar" and "Peter Magyar" exactly that, so the reported fix produced a page
    # with no link where there had been one.
    #
    # The shape of the answer is the upgrade pass's, three screens down: a link this run
    # just wrote is accounted for by the NEXT pass's group-1 encounter rather than counted
    # twice. Staged rather than recorded directly, because within one pass a bare mention
    # linked early in a line and a pre-existing link later in it ARE two mentions, and the
    # second must still be stripped.
    _created_at: set = set()
    _new_credits: set = set()
    _sec_of, _sec_n = [], 0
    for _i in range(len(lines)):
        if is_heading[_i]:
            _sec_n += 1
        _sec_of.append(_sec_n)

    for title, link_path in title_map:
        needed = _title_tokens_cache.get(title)
        if needed is None:
            needed = frozenset(re.findall(r"\w+",
                                          _fold_diacritics(title).lower()))
            _title_tokens_cache[title] = needed
        if needed and not needed <= body_tokens:
            continue
        # Group 1: an existing complete link — pass through unchanged (never nest links inside).
        # Group 2: the title bare or with a sub-span already linked — replace with new link.
        # Compiling this pattern is the expensive part (_title_alts emits an alternative
        # for every contiguous word sub-span of a multi-word title), and it depends only
        # on the title text, not on this target page — so it's cached across autolink
        # calls rather than recompiled from scratch every time, for every title, on
        # every page touched in an ingest.
        #
        # A cache HIT is taken here, because it is a dict lookup. A MISS is left to the
        # substitution site, which only runs on a line this title could actually appear
        # on — see the lazy-compilation note there. `None` already means "not compiled",
        # so this needs no sentinel of its own.
        combined = _title_regex_cache.get(title)
        # Link the FIRST mention in each section's prose, and every mention in a list or
        # table row. Later prose mentions are left bare — and an existing link on one is
        # removed, or the rule would only ever apply to newly written text while the
        # ~9,000 pages written before it kept every repeat.
        #
        # Scoped per section rather than per page because these pages are not
        # Wikipedia-shaped: donald-trump.md is 136KB across twenty-odd sections, and one
        # link at the very top leaves the rest of it with no navigation at all. A section
        # here is about what an article is there.
        _title_toks = needed
        # The page this title points at, as the shared record keys it. Resolved once per
        # title rather than per line: every name for one page must land on the same key,
        # or the sharing does nothing.
        _page_key = link_path.rsplit("/", 1)[-1]
        _seen_key = [None]     # (page, section) for the line being walked
        _cur_i = [0]           # index of that line, for the created-link credit
        # The title's longest word, lowercased. A necessary condition for this title to
        # match anything on a line, and the single biggest saving in the whole loop: the
        # token prefilter above only says the title's words are somewhere in the BODY, so
        # without this the combined regex is run over every line for every candidate
        # title. Profiling a 119KB page against 9,600 titles showed 731,390 calls into
        # the replacer — the regex matching every existing link on every line, for every
        # title, almost all of which could not possibly match.
        # The longest \w+ TOKEN, not the longest whitespace-word: a word carrying a
        # typographic character ("Noah’s") would never be found in a line spelling it the
        # other way, and the probe would reject the line before the flexible pattern could
        # match it. Tokens carry no punctuation, so they compare cleanly.
        # Derived from the cached token set rather than recomputed: `needed` is already
        # this title's \w+ tokens, lowercased and folded, so the longest of them IS the
        # probe by construction. Folding the title again here cost ~10% of a whole-page
        # autolink, because it is once per candidate title per page — ~9,600 calls.
        _probe = max(needed, key=len, default="")
        _upgrade = _UPGRADE_PENDING      # compiled lazily; see below

        def _points_here(url: str) -> bool:
            """Does this link target the page this title lives on? Compared resolved, so
            a link written with a different number of ../ still counts.

            The fast path is the one that fires: a link this autolinker wrote carries
            exactly the string it is about to write. resolve() touches the filesystem, and
            a 136KB page carrying hundreds of links would otherwise pay for it on every
            match of every title.
            """
            u = url.split("#", 1)[0]
            if u == link_path:
                return True
            if not u or "://" in u or u.startswith("mailto:"):
                return False
            hit = _resolve_memo.get((u, link_path))
            if hit is None:
                try:
                    hit = ((target_p.parent / u).resolve()
                           == (target_p.parent / link_path).resolve())
                except (OSError, ValueError):
                    hit = False
                _resolve_memo[(u, link_path)] = hit
            return hit

        # Any link pointing at this title's page must contain that page's filename, so a
        # plain substring test rejects the overwhelming majority without parsing
        # anything. Skipping this cost 19x: group 1 matches EVERY existing link on the
        # line, for every candidate title, so a 63KB page with 1,200 links ran the parse
        # and the token comparison the better part of a million times — 1.1s became 20.9s.
        _basename = link_path.rsplit("/", 1)[-1]

        def _replacer(m, _lp=link_path, _always=False):
            if m.group(1):                      # an existing complete link
                if _basename not in m.group(1):
                    return m.group(1)           # cannot be ours; nothing to parse
                inner = _INNER_LINK_RE.match(m.group(1))
                if not inner or not _points_here(inner.group(2)):
                    return m.group(1)           # someone else's link, or external
                # Only ever unwrap a link this autolinker would itself have written:
                # same page AND the display text is the title. A hand-written
                # "[the outbreak](../entities/pa-outbreak.md)" is not ours to strip.
                # Folded on both sides, or a repeat written "[Peter Magyar](…)" is not
                # recognised as one of this title's own links and the once-per-section
                # rule stops applying to exactly the pages this fix just connected.
                if frozenset(_WORD_RE.findall(
                        _fold_diacritics(inner.group(1)).lower())) != _title_toks:
                    return m.group(1)
                if _always:
                    return m.group(1)           # a list row always keeps its link
                if _seen_key[0] in _linked_here:
                    _credit = (_page_key, _cur_i[0])
                    if _credit in _created_at:
                        # This is the link an earlier pass wrote on this line for this
                        # page, not a second mention. Keep it, and spend the credit so a
                        # genuine repeat further along still gets stripped.
                        _created_at.discard(_credit)
                        return m.group(1)
                    return inner.group(1)       # a repeat in prose — unlink it
                _linked_here.add(_seen_key[0])
                return m.group(1)
            display = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(2))
            if not _always and _seen_key[0] in _linked_here:
                return display                  # already linked in this section
            if not _always:
                _linked_here.add(_seen_key[0])
                _new_credits.add((_page_key, _cur_i[0]))
            return f"[{display}]({_lp})"

        changed = False
        for i, line in enumerate(lines):
            if is_heading[i] or is_fenced[i]:
                continue                        # section ordinal comes from _sec_of
            # `needed` rather than the longest token alone: see `lines_tokens`. The
            # `_probe` substring test is kept as the cheap first half — one `in` against
            # a string is faster than building nothing at all, and it rejects most lines
            # before the subset test runs.
            if not line or _probe not in lines_lower[i]:
                continue
            if needed and not needed <= lines_tokens[i]:
                continue
            _seen_key[0] = (_page_key, _sec_of[i])
            _cur_i[0] = i
            _always = is_listish[i]
            # Upgrade first: a shorter title already linked inside this one's phrase. Only
            # on lines that carry a link at all, which is a cheap substring test and skips
            # almost every line. It always upgrades: correcting a wrong target matters
            # more than the once-per-section rule, and the combined pass below accounts
            # for the mention when it meets the link this leaves behind.
            if _upgrade is _UPGRADE_PENDING and "](" in line:
                # Compiled on the first line that could actually use it: a line this
                # title might appear on AND that carries a link. A title never meeting
                # both never pays for the pattern, which is the larger half of the two.
                _upgrade = _title_upgrade_re(title)
            if _upgrade not in (None, _UPGRADE_PENDING) and "](" in line:
                def _up_repl(m, _lp=link_path):
                    if "](" not in m.group(0):
                        # Bare text: that is group 2's job, and doing it here would skip
                        # the once-per-section accounting the combined pass performs.
                        return m.group(0)
                    # Every "](" consumed must have its own "[" inside the match, or the
                    # match began in the MIDDLE of somebody else's link. Without this the
                    # shorter title "Monterey County" matches the tail of
                    # "[CASA of Monterey County](…)" and rewrites it to
                    # "[CASA of [Monterey County](…)](…)" — manufacturing exactly the
                    # malformed [[a](b)](c) shape that took one page to twenty-eight
                    # layers. A pass that repairs nesting must not be able to create it.
                    _depth = 0
                    for _k, _ch in enumerate(m.group(0)):
                        if _ch == "[":
                            _depth += 1
                        elif _ch == "]" and m.group(0)[_k + 1:_k + 2] == "(":
                            _depth -= 1
                            if _depth < 0:
                                return m.group(0)
                    # Deliberately does NOT touch _seen. The combined pass runs over this
                    # same line next, meets the link this just wrote at group 1, and marks
                    # the mention there. Setting it here instead made the combined pass
                    # read its own new link as a repeat and unlink it again — three golden
                    # cases went from a correct link to no link at all.
                    #
                    # Out of the f-string: a backslash in an f-string expression is a
                    # syntax error before Python 3.12, and this has to run on the jail.
                    _disp = _MD_LINK_RE.sub(r"\1", m.group(0))
                    return f"[{_disp}]({_lp})"
                _upgraded = _upgrade.sub(_up_repl, line)
                if _upgraded != line:
                    lines[i] = line = _upgraded
                    lines_lower[i] = _fold_diacritics(_upgraded).lower()
                    lines_tokens[i] = frozenset(re.findall(r"\w+", lines_lower[i]))
                    changed = True
            # Compiled on the first line this title could actually appear on, not once
            # per candidate title. `_title_alts` emits an alternative per contiguous word
            # sub-span, so the pattern grows superlinearly with the name: measured at
            # 0.9ms for a one-word title, 38.9ms at five words and 105.8ms at seven.
            #
            # CLAUDE.md records this being measured and REJECTED, and that measurement was
            # right about the page it was taken on. On a 141KB page 100% of the titles
            # surviving the body prefilter reach a line, so deferring saves nothing. The
            # gate's selectivity is a function of how many lines there are: on a
            # 1.7KB page only 18.3% of survivors reach one, so 81.7% of the compiles were
            # for titles that never ran. A small page is the common case for a curation
            # pass — emptying a one-word page writes ~200 characters — and it was the
            # expensive one.
            if combined is None:
                combined = _build_title_regex(title)
            # functools.partial rather than a lambda: this is called once per regex
            # match, which the profile put at 731,390 times on a large page, and the
            # extra Python frame is pure overhead at that count.
            new_line = combined.sub(_partial(_replacer, _always=_always), line)
            # Only now, so the pass that created a link cannot also credit itself with it.
            _created_at |= _new_credits
            _new_credits.clear()
            if new_line != line:
                lines[i] = new_line
                lines_lower[i] = _fold_diacritics(new_line).lower()
                lines_tokens[i] = frozenset(re.findall(r"\w+", lines_lower[i]))
                changed = True
        if changed:
            linked += 1

    result = "\n".join(lines)

    new_content = frontmatter + result
    elapsed = time.time() - _t0_autolink
    if new_content == content:
        log.debug("autolink: no changes in %s (%.1fs, %d titles)", target_str, elapsed, len(title_map))
        return f"Autolink: no changes in {target_str}."
    if args.get("dry_run"):
        # Everything above is pure computation; only the write below has an effect. So a
        # dry run is just this early return — the reported count is exactly what a real
        # run would do.
        return f"Would autolink {linked} title(s) in {target_str} (dry run — nothing written)."
    # COMPARE-AND-SWAP, and this is the whole reason `expect` exists. `new_content` was
    # built from `content`, read at the top of this function — and on donald-trump.md that
    # read was ninety seconds ago, against 22,174 titles. Writing it unconditionally lays
    # the page as it was at the START of this pass back over every edit that landed during
    # it, which is how a `replace_passage` reported "Replaced 225 chars with 545" and left
    # the section byte-identical, and how a page got BIGGER after a deletion (the deleted
    # text came back, newly linked). Losing the race costs LINKS and never TEXT, which is
    # the trade this file already claimed to make and did not.
    try:
        _atomic_write(target_p, new_content, expect=content)
    except StaleWriteError as e:
        log.info("autolink: %s — %s; relinking from the current text", target_str, e)
        _mark_link_dirty(target_str_rel(target_p))
        return f"Autolink superseded by a newer write to {target_str}; it will be relinked."
    log.debug("autolink: linked %d title(s) in %s (%.1fs, %d titles checked)", linked, target_str, elapsed, len(title_map))
    return f"Autolinked {linked} title(s) in {target_str}."


def begin_write_scope() -> None:
    """Start a fresh version-history scope on this thread.

    _snapshot_version records one revision per page per scope, so that an ingest writing a
    page several times (a section edit, then autolink, then the sources section) leaves one
    revision showing the page before the ingest rather than three mid-pipeline states.
    init_session() opens a scope for each job; a web request that writes needs to open one
    too, or a second edit arriving on a kept-alive connection — same thread, no init_session
    between — would silently not be recorded.
    """
    _ctx()._session_snapshotted = set()


def relink_all(progress=None, should_stop=None, pages=None, dry_run=False) -> dict:
    """Autolink every page. See _relink_all_impl."""
    # title_map_sweep(): this sweep builds the map once and is the only writer, so the
    # per-call mtime backstop is quadratic waste here. See title_map_sweep().
    with write_reason("relink"), title_map_sweep():
        return _relink_all_impl(progress, should_stop, pages, dry_run)


def _relink_all_impl(progress=None, should_stop=None, pages=None, dry_run=False) -> dict:
    """Re-run the autolinker over every wiki page.

    A page is normally autolinked only while an ingest is touching it, against the titles
    that existed at that moment — so a page written before its subjects had pages keeps
    those mentions as plain text forever. Nothing re-examines it later. This is the sweep
    that fixes that, and it is deliberately not part of any automatic pass: cost per page
    grows with the number of titles, so the whole sweep is quadratic in the size of the
    wiki (measured ~0.25s/page against 2,000 titles), which is minutes-to-an-hour of work
    and has no business inside a request or at the end of every ingest.

    progress(done, total, path) is called per page; should_stop() aborts between pages.
    pages limits the run to specific pages (Path objects) instead of the whole wiki;
    dry_run reports what would change without writing.
    """
    if pages is None:
        pages = [p for p in wiki_pages()
                 if p.name != "index.md" and p.relative_to(WIKI_DIR).as_posix() != "log.md"]
    total = len(pages)
    begin_write_scope()
    _titles_start = len(_build_title_map())  # once, up front — every page reuses the cache
    changed = scanned = 0
    changed_pages = []
    t0 = time.time()
    log.info("relink_all: starting over %d page(s)%s", total, " (dry run)" if dry_run else "")
    for p in pages:
        if should_stop and should_stop():
            log.info("relink_all: stopped after %d/%d page(s)", scanned, total)
            break
        scanned += 1
        try:
            res = _autolink({"path": f"wiki/{p.relative_to(WIKI_DIR).as_posix()}",
                             "dry_run": dry_run})
            if res.startswith(("Autolinked", "Would autolink")):
                changed += 1
                changed_pages.append(p.relative_to(WIKI_DIR).as_posix())
        except OSError as e:
            log.warning("relink_all: %s failed: %s", p, e)
        if progress:
            # `changed` too, not just position: the page named here is only where the scan
            # has reached, and without a running count there is no way to tell a sweep
            # that is finding work from one that is finding none.
            progress(scanned, total, p.relative_to(WIKI_DIR).as_posix(), changed)
    elapsed = time.time() - t0
    # A page is autolinked against the titles that exist at that moment, so a title created
    # while the sweep is running is missed by every page already passed — and the next
    # sweep picks those up, which looks like the tool failing to converge. Report the
    # movement so that is visible rather than mysterious. Common single-word titles are the
    # worst case: one new page called "Block" or "Acting" matches hundreds of pages.
    _titles_end = len(_build_title_map())
    log.info("relink_all: %d/%d page(s) scanned, %d changed, %.0fs (titles %d -> %d)",
             scanned, total, changed, elapsed, _titles_start, _titles_end)
    return {"scanned": scanned, "total": total, "changed": changed, "elapsed": elapsed,
            "titles_start": _titles_start, "titles_end": _titles_end,
            "changed_pages": changed_pages}


def _fix_wiki_links(_args: dict) -> str:
    """Scan all wiki pages and fix relative links missing a ../ prefix."""
    import re

    SUBDIRS = ("sources", "entities", "concepts", "synthesis")
    bad_link_re = re.compile(
        r'\((\.\.\./)*((?:' + '|'.join(SUBDIRS) + r')/[^)#\s]+\.md)\)'
    )

    total_fixed = 0
    pages_fixed = 0

    for sd in SUBDIRS:
        d = WIKI_DIR / sd
        if not d.is_dir():
            continue
        for page in d.glob("*.md"):
            if page.name == "index.md":
                continue
            text = page.read_text(encoding="utf-8", errors="replace")
            original = text

            def _fix(m, _text=None):
                inner = m.group(2)
                return f"(../{inner})"

            text, n = bad_link_re.subn(_fix, text)

            if n and text != original:
                _atomic_write(page, text)
                total_fixed += n
                pages_fixed += 1

    if total_fixed == 0:
        return "No bad wiki links found — nothing to fix."
    return f"Fixed {total_fixed} bad link(s) across {pages_fixed} page(s)."


def search_wiki_core(query: str, wiki_dir: Path) -> dict:
    """Parse a search query and return structured results.

    Query tokens:
      in:<subdir>     restrict to a wiki subdirectory (sources/entities/concepts/synthesis)
      tag:<value>     require a tag in frontmatter
      after:YYYY-MM-DD  require created >= date
      before:YYYY-MM-DD require created <= date
      <keyword>       AND-matched against page text (case-insensitive)
      OR              separates alternatives within a group: foo OR bar baz → (foo|bar) AND baz

    Returns a dict with keys:
      keywords   list[str]
      scope      str | None
      results    list of dicts: {score, title, path (Path), rel (str), snippet, lines, created}
      error      str | None
    """
    _VALID_SUBDIRS = {"sources", "entities", "concepts", "synthesis"}
    _META_STEMS = {"log", "index", "lint"}
    _SYS_FIELDS = re.compile(r'^(sources|created|raw_source):[ \t].*', re.MULTILINE)
    _LINK_URL_RE = re.compile(r'\]\([^)]*\)')
    _SKIP_SNIPPET = re.compile(r'^(sources|created|raw_source):')

    scope = None
    required_tag = None
    after_date = None
    before_date = None
    kw_tokens = []

    for t in query.split():
        tl = t.lower()
        if tl.startswith("in:"):
            scope = tl[3:].strip("/")
        elif tl.startswith("tag:"):
            required_tag = tl[4:]
        elif tl.startswith("after:"):
            after_date = tl[6:]
        elif tl.startswith("before:"):
            before_date = tl[7:]
        else:
            kw_tokens.append(t)

    if not kw_tokens and not required_tag and not after_date and not before_date:
        return {"keywords": [], "scope": scope, "results": [], "error": "no search terms provided"}

    # Split kw_tokens on literal "OR" to build AND-of-OR-groups.
    # "foo OR bar baz" → [[foo,bar],[baz]] — page must match (foo|bar) AND baz.
    or_groups: "list[list]" = []
    lit_groups: "list[list]" = []        # the same keywords as lowercase literals
    prev_was_or = False
    for t in kw_tokens:
        if t.upper() == "OR":
            prev_was_or = True
            continue
        p = re.compile(re.escape(t), re.IGNORECASE)
        if prev_was_or and or_groups:
            or_groups[-1].append(p)
            lit_groups[-1].append(t.lower())
        else:
            or_groups.append([p])
            lit_groups.append([t.lower()])
        prev_was_or = False

    # Flatten for display / scoring
    patterns = [p for g in or_groups for p in g]

    # **The cheap prefilter.** Reported as "search is pretty slow". Measured at 2,000 pages
    # / 17.8 MB: ~420ms for a query matching NOTHING, because every page paid two full-text
    # regex substitutions — `_SYS_FIELDS`, then the link-URL rewrite — BEFORE a single
    # keyword was tested. Two fresh copies of every page in the wiki, per query, to decide
    # that none of them matched. The autolinker learned this exact lesson twice (the
    # per-title token prefilter, then the per-line probe); search never did.
    #
    # Both substitutions only DELETE text, so a keyword absent from the raw bytes is absent
    # from the rewritten text as well: testing the raw text first can only admit pages that
    # still need the full check, never reject a real hit. One `.lower()` and a plain `in`
    # stands in for both `re.sub` passes on every page that cannot match.
    #
    # **But a deletion can forge an adjacency, which is why this is gated rather than
    # unconditional.** The link rewrite turns `](URL)` into `]()`, so a keyword containing
    # `]`, `(` or `)` could match the rewritten text while being absent from the raw text,
    # and the prefilter would then skip a page that really matches. Dropping a whole
    # `sources:` line joins two lines the same way, but a keyword cannot contain a newline —
    # `query.split()` guarantees that. So the prefilter runs only when every keyword is free
    # of bracket characters, which is every ordinary query; anything else takes the old path
    # and is merely slow, which is the right way round to be wrong.
    _prefilter_ok = all(c not in t for g in lit_groups for t in g for c in "]()")

    if scope and scope in _VALID_SUBDIRS:
        search_root = wiki_dir / scope
        exclude_sources = False
    else:
        search_root = wiki_dir
        exclude_sources = True

    results = []
    _sources_dir = wiki_dir / "sources"      # hoisted: it was rebuilt once per page
    for f in wiki_pages(search_root):
        if exclude_sources and f.is_relative_to(_sources_dir):
            continue
        if f.stem in _META_STEMS:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # The prefilter, ahead of everything else that allocates. A page none of the
        # keywords appear in anywhere cannot match once text has been removed from it.
        low = text.lower() if _prefilter_ok else ""
        if _prefilter_ok and lit_groups:
            if not all(any(lit in low for lit in g) for g in lit_groups):
                continue

        fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        fm_text = fm.group(1) if fm else ""

        # tag: filter
        if required_tag:
            if not fm:
                continue
            tags_line = next((l for l in fm_text.splitlines() if l.startswith("tags:")), "")
            page_tags = [t.strip().strip('"').lower() for t in tags_line.split(":", 1)[-1].strip().strip("[]").split(",") if t.strip().strip('"')]
            if required_tag not in page_tags:
                continue

        # date filters — read created: from frontmatter
        created = ""
        if fm:
            for line in fm_text.splitlines():
                if line.startswith("created:"):
                    created = line.split(":", 1)[1].strip()
                    break
        if after_date and created and created < after_date:
            continue
        if before_date and created and created > before_date:
            continue
        # If a date filter is set but the page has no created: field, exclude it.
        if (after_date or before_date) and not created:
            continue

        # Strip system fields and link URLs before keyword scoring.
        #
        # On the literal path the substitutions run on the LOWERED copy and the matching is
        # done with `in` and `str.count`, which is what actually made search fast: the
        # expensive part was never the substitutions, it was `re.IGNORECASE` matching and
        # `findall` building a list of every hit just to measure its length. One `.lower()`
        # serves the prefilter, the exact check and the score, so the allocation the
        # prefilter adds is paid back several times over.
        if _prefilter_ok:
            searchable = _SYS_FIELDS.sub('', low)
            searchable = _LINK_URL_RE.sub(']()', searchable)
            if lit_groups and not all(any(lit in searchable for lit in g)
                                      for g in lit_groups):
                continue
            score = (sum(searchable.count(lit) for g in lit_groups for lit in g)
                     if lit_groups else 1)
        else:
            searchable = _SYS_FIELDS.sub('', text)
            searchable = _LINK_URL_RE.sub(']()', searchable)
            if or_groups and not all(any(p.search(searchable) for p in g)
                                     for g in or_groups):
                continue
            score = (sum(sum(1 for _ in p.finditer(searchable)) for p in patterns)
                     if patterns else 1)
        if not score:
            continue

        title = f.stem
        if fm:
            for line in fm_text.splitlines():
                if line.startswith("title:"):
                    title = line.split(":", 1)[1].strip().strip('"')
                    break

        # First matching line for snippet
        snippet = ""
        snippet_lines = []
        file_lines = text.splitlines()
        for i, line in enumerate(file_lines):
            if _SKIP_SNIPPET.match(line.strip()):
                continue
            if patterns and any(p.search(line) for p in patterns):  # any pattern for snippet
                snippet = line.strip()[:120]
                snippet_lines = file_lines[max(0, i - 2):i + 3]
                break

        rel = "wiki/" + str(f.relative_to(wiki_dir))
        results.append({
            "score": score,
            "title": title,
            "path": f,
            "rel": rel,
            "snippet": snippet,
            "lines": snippet_lines,
            "created": created,
        })

    results.sort(key=lambda x: -x["score"])
    return {"keywords": kw_tokens, "scope": scope, "results": results, "error": None}


_SEARCH_HARD_LIMIT = 2


def _search_wiki(args: dict) -> str:
    """Keyword search across all wiki pages. Returns matching pages with title, path, snippet.
    Supports in:<subdir>, tag:, after:YYYY-MM-DD, before:YYYY-MM-DD filter tokens."""
    query = args.get("query", "").strip()
    if not query:
        return "Error: query is required."

    # Enforce per-session search limit per normalized query term.
    # Strip scope/filter tokens to get the bare keyword for counting.
    _norm_key = " ".join(
        t.lower() for t in query.split()
        if not t.startswith(("in:", "tag:", "after:", "before:"))
    )
    ctx = _ctx()
    counts = ctx._session_search_counts
    counts[_norm_key] = counts.get(_norm_key, 0) + 1
    if counts[_norm_key] > _SEARCH_HARD_LIMIT:
        log.warning("search_wiki hard limit reached for %r (count=%d) — blocking repeat search",
                    _norm_key, counts[_norm_key])
        return (
            f"Search limit reached: '{_norm_key}' has already been searched "
            f"{_SEARCH_HARD_LIMIT} times this session. "
            "Do not search for this term again. Treat as not found and proceed."
        )

    res = search_wiki_core(query, WIKI_DIR)
    if res["error"]:
        return f"Error: {res['error']}."

    keywords = res["keywords"]
    scope = res["scope"]
    results = res["results"]

    _VALID_SUBDIRS = {"sources", "entities", "concepts", "synthesis"}
    scope_desc = f" in {scope}/" if scope and scope in _VALID_SUBDIRS else ""
    kw_desc = " ".join(keywords) if keywords else "(date/tag filter only)"

    if not results:
        return f"No wiki pages found matching: {kw_desc}{scope_desc}"
    lines = [f"Found {len(results)} page(s) matching '{kw_desc}'{scope_desc}:\n"]
    for r in results[:10]:
        lines.append(f"- [{r['title']}]({r['rel']})")
        if r["snippet"]:
            lines.append(f"  > {r['snippet']}")
    return "\n".join(lines)


def _search_raw(args: dict) -> str:
    """Keyword search across all raw source files. Returns filename, source URL, and snippet."""
    import re
    query = args.get("query", "").strip()
    if not query:
        return "Error: query is required."
    keywords = query.split()
    if not keywords:
        return "Error: no search keywords provided."
    patterns = [re.compile(re.escape(kw), re.IGNORECASE) for kw in keywords]

    results = []
    for f in sorted(RAW_DIR.rglob("*")):
        if not f.is_file() or f.name.startswith(".") or f.name == "index.md":
            continue
        if f.suffix not in (".md", ".txt", ".html", ".url"):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Strip link URLs so path tokens don't create false matches
        searchable = re.sub(r'\]\([^)]*\)', ']()', text)
        if not all(p.search(searchable) for p in patterns):
            continue
        score = sum(len(p.findall(searchable)) for p in patterns)
        # Extract title and url from frontmatter if present
        title = f.stem
        source_url = ""
        fm = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        if fm:
            for line in fm.group(1).splitlines():
                if line.startswith("title:"):
                    title = line.split(":", 1)[1].strip().strip('"')
                elif line.startswith("url:"):
                    source_url = line.split(":", 1)[1].strip().strip('"')
        # Find first matching line for snippet
        snippet = ""
        body_start = (text.index("---", 3) + 3) if text.startswith("---") and "---" in text[3:] else 0
        for line in text[body_start:].splitlines():
            if any(p.search(line) for p in patterns):
                snippet = line.strip()[:120]
                break
        rel = str(f.relative_to(REPO_ROOT))
        results.append((score, title, rel, source_url, snippet))

    results.sort(key=lambda x: -x[0])
    if not results:
        return f"No raw files found matching: {' '.join(keywords)}"
    lines = [f"Found {len(results)} raw file(s) matching '{' '.join(keywords)}':\n"]
    for _, title, rel, source_url, snippet in results[:15]:
        url_suffix = f" — {source_url}" if source_url else ""
        lines.append(f"- {rel} ({title}){url_suffix}")
        if snippet:
            lines.append(f"  > {snippet}")
    return "\n".join(lines)


def _create_file(args: dict) -> str:
    """Write a new wiki page with auto-populated frontmatter."""
    import datetime, re
    path    = args.get("path", "")
    title   = args.get("title", "")
    pg_type = args.get("type", "")
    tags    = args.get("tags", [])
    body    = args.get("body", "")
    sources = args.get("sources", [])
    url     = args.get("url", "")
    if not url and pg_type == "source":
        url = _ctx()._current_inbox_url

    if not path:
        return ("Error: create_file requires a 'path', e.g. "
                "{\"path\": \"wiki/entities/foo.md\", \"title\": \"Foo\", \"type\": \"entity\", "
                "\"body\": \"...\"}. Resend the call.")

    # Path first, then the arguments, then the content. Checking the content of a
    # page before checking whether it may be created at all reports the wrong
    # problem: an ingest was told its type was invalid for a page that already
    # existed and should never have been created, and spent a round on it.
    p = REPO_ROOT / path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return f"Error: create_file only writes inside wiki/. Got: {path}"

    # Section 4's filename convention was documented but never verified. A bad slug is
    # permanent (the file is created under it) and shows up in every relative link to the
    # page, so check it at the one moment it can still be corrected for free.
    if p.suffix != ".md" or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", p.stem):
        # Principle 4: name the call, not the constraint. This used to describe the
        # convention and leave the model to apply it — and an observed ingest resent the
        # identical path over and over, each round costing a full request, until the
        # day's quota was gone. The corrected path is computable here, so it is given.
        # The containment check above already passed, so this relative_to cannot raise.
        _fixed = _slug_for(p.stem) or _slug_for(title or "") or "page-name"
        _rel = p.resolve().relative_to(WIKI_DIR.resolve()).parent.as_posix()
        _suggest = f"wiki/{_fixed}.md" if _rel in ("", ".") else f"wiki/{_rel}/{_fixed}.md"
        return (
            f"Error: create_file refused — filename {p.name!r} is not a valid slug. Use "
            f"lowercase-hyphenated-words.md: lowercase letters and digits only, single "
            f"hyphens between words, no spaces, underscores, dots, parentheses or "
            f"capitals.\n\n"
            f"Resend the SAME call with path=\"{_suggest}\" if that names the page "
            f"you meant — everything else in the call is fine and does not need "
            f"rewriting. If the path above ran two arguments together, the rest of what "
            f"followed the filename was lost and must be resent as its own argument."
        )

    # Existence is checked here, before the argument and content checks below,
    # because it needs nothing but the path and it changes what the caller should
    # do: there is no point reporting a missing title for a page that must not be
    # created at all. Getting this second cost an ingest a full round.
    _subdir = p.parent.name

    if p.exists():
        # Re-ingesting a raw file whose source page already exists: adopt it as this
        # session's source page instead of just failing. Otherwise _current_source_page
        # stays empty and every entity updated afterwards silently loses its source
        # attribution — the frontmatter merge and the post-process repair are both
        # keyed off it. Only adopt when the existing page came from the same raw file,
        # so a genuine slug collision between two different articles still errors.
        if (_subdir == "sources" and _ctx()._current_inbox_path
                and not _ctx()._current_source_page):
            _existing_raw = ""
            _m = re.search(r'^raw_source:\s*["\']?([^"\'\n]+)',
                           p.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
            if _m:
                _existing_raw = _m.group(1).strip()
            if _existing_raw and _existing_raw == _ctx()._current_inbox_path:
                _ctx()._current_source_page = str(p.relative_to(WIKI_DIR))
                log.info("create_file: adopted existing source page %s for re-ingest of %s",
                         _ctx()._current_source_page, _ctx()._current_inbox_path)
                return (
                    f"Note: {path} already exists for this raw source, and has been adopted as "
                    f"this session's source page — its content is unchanged and correct. Do not "
                    f"try to create or update it. Continue with Steps 5 and 6: update the entity "
                    f"and concept pages for this source."
                )
        # Hand back the existing content instead of just refusing — the same round-trip
        # elimination as update_file's unread-page refusal. _read_file also marks it read,
        # so the follow-up update_file call is not refused by the read-before-update guard.
        _current = _read_file(path)
        if not isinstance(_current, str):
            return f"Error: create_file refused — {path} already exists. Use update_file to update existing pages."
        return (
            f"Error: create_file refused — {path} already exists. Its current content is below, "
            f"and is now marked as read. Call update_file with your changes merged into it — "
            f"do NOT call read_file first.\n\n"
            f'<file path="{path}">\n{_current}\n</file>'
        )

    # The page does not exist at THIS path — and that was the only duplicate check here.
    # `_resolve_page` is the one place that decides create-vs-update, and the observed
    # duplicate was made by precisely this call: an ingest updated
    # `entities/commission-of-fine-arts.md` early on and, twenty rounds later, created
    # `entities/u-s-commission-of-fine-arts.md`. `lookup_titles` and `done()`'s worklist
    # both share that resolver and both would now route this to UPDATE, but neither is on
    # this path — nothing stopped the call that actually wrote the file.
    #
    # Safe to refuse on, because `_resolve_page` only ever DECLARES a match: an exact
    # title or alias, the page's own slug, a spelled-out initialism, or a leading national
    # qualifier. It is the same answer `lookup_titles` gives for this name in the same
    # session, so a refusal here cannot contradict the routing the model was handed.
    if args.get("title") and path.startswith("wiki/"):
        try:
            _existing = _resolve_page(
                str(args["title"]),
                {t.lower(): rel for t, rel in _build_title_map()})
        except Exception:
            _existing = ""
        _want = path[len("wiki/"):]
        if _existing and _existing != _want and not _existing.startswith("sources/"):
            return (
                f"Error: create_file refused — '{args['title']}' already has a page: "
                f"wiki/{_existing}. The two names differ, the subject does not, and a "
                f"second page would split it in two: links, sources and every later "
                f"ingest would land on one or the other at random.\n\n"
                f"Update the existing page instead — update_section(path="
                f"'wiki/{_existing}', section=…, content=…) for the section your material "
                f"belongs in. If it genuinely is a DIFFERENT subject, the two names are "
                f"too close to tell apart: give this one a title that distinguishes it."
            )

    _missing_args = [k for k in ("title", "type") if not args.get(k)]
    if _missing_args:
        return (f"Error: create_file is missing {' and '.join(_missing_args)}. "
                f"You sent: {sorted(k for k in args if args.get(k))}. Resend with "
                f"{' and '.join(_missing_args)} included.")

    # The LLM occasionally appends junk to the type argument (stray tokens, template
    # placeholders). Keep only the leading identifier and validate it — a malformed
    # type: line silently disables ## Sources rendering downstream.
    _type_m = re.match(r"[A-Za-z][A-Za-z0-9_-]*", str(pg_type).strip())
    pg_type = _type_m.group(0).lower() if _type_m else ""
    # Same structural rule as every other write path: a page never has one heading twice.
    # Cheaper to refuse here than to let a page be born needing a manual merge.
    # From here the checks COLLECT rather than return. A create_file call can be wrong in
    # several independent ways at once, and returning the first one found costs a round
    # per problem: an observed ingest spent three refusals and three minutes on one page,
    # told about its missing Overview, then — after fixing that — told it needed a source
    # page first, which had been true the whole time. Each round is a full model call.
    _problems: list = []

    _dupes = _heading_dupes(body)
    if _dupes:
        _problems.append(
            f"The body repeats "
            f"{'these headings' if len(_dupes) > 1 else 'this heading'}: "
            f"{', '.join(repr(d) for d in _dupes)}. Merge everything belonging under each "
            f"one into a single section."
        )

    # A new page is the one place with no pre-existing damage to work around, so both
    # structural rules apply outright rather than as a delta.
    body, _renamed, _collided = _absorb_date_qualifiers(body, "", title)
    for _before, _after in _renamed:
        log.info("create_file: %s — dropped the date qualifier from '%s', now '%s'",
                 path, _before, _after)
    _bad = _bad_headings(body, title)
    if _bad:
        _problems.append(_bad_heading_error("create_file", _bad, title, _collided, bare=True))

    if pg_type not in _VALID_PAGE_TYPES:
        return (f"Error: type must be one of {', '.join(sorted(_VALID_PAGE_TYPES))}. "
                f"Got: {args.get('type')!r}")

    # A page title is never all-lowercase under the "Title-case, human readable" rule —
    # this is the cheapest reliable signal that the LLM copied a bare name straight out of
    # a ## Concepts/## Entities list without capitalizing it. Refuse rather than silently
    # creating a lowercase-titled page: matching is case-insensitive (search_wiki,
    # lookup_titles, the autolinker) so this never breaks linking, but it makes the page
    # display lowercase everywhere — the index, ## Sources back-references, headings.
    # Only single-word-or-more alphabetic titles are checked; titles the LLM cannot get
    # meaningfully wrong (pure numbers, etc.) are left alone.
    if title and title == title.lower() and any(c.isalpha() for c in title):
        _problems.append(
            f"The title {title!r} is all lowercase. Page titles are Title Case "
            f"(e.g. \"European Union\", not \"european union\"). Do not just call .title() "
            f"blindly — keep acronyms like \"EU\" or \"NASA\" and proper nouns capitalized "
            f"correctly."
        )


    # "Required sections" for source pages were documented and never checked — and a
    # source page is immutable once written ("you get one shot"), so a thin one is
    # permanent. Worse, Steps 5-6 and done()'s completeness check both read the page's
    # ## Entities / ## Concepts lists: if those sections are missing, the whole
    # entity/concept chain has nothing to work from and silently does nothing. Verify
    # before writing, so a refusal costs nothing and the agent can simply resend.
    if pg_type == "source":
        _required = ("Summary", "Claims", "Entities", "Concepts")
        _missing = [s for s in _required
                    if not re.search(r"^#{1,6}\s*" + s + r"\s*$", body, re.MULTILINE)]
        if _missing:
            _problems.append(
                f"The source page is missing required section(s): {', '.join(_missing)}. "
                f"A source page cannot be edited after it is written, and Steps 5 and 6 "
                f"read its '## Entities' and '## Concepts' lists to decide which pages to "
                f"create or update — without them this ingest cannot do its job. Add the "
                f"missing section(s) as '## <Name>' headings."
            )

        # The names in those lists are checked for the same reason the title is, and more
        # urgently: a source page cannot be edited afterwards, so a lowercased list is
        # permanent, and Step 5 turns each row into a page TITLE. LOBOTOMY.md says to
        # write each name "exactly as a human would read it aloud" — instruction only,
        # and an observed ingest lowercased the lot.
        #
        # Flagged on the RATIO, not per row. Some names really are lowercase — bell hooks,
        # danah boyd, iPhone — and a per-row rule would refuse those with no way to say
        # "yes, really". A majority of rows being lowercase is not a name, it is a habit.
        # The same reader `_listed_names` uses, so the rows this refuses over are exactly
        # the rows done() will demand pages for. Bullet-only patterns in both meant a
        # numbered list, a table or bare lines were checked by neither.
        #
        # **Per SECTION, because pooling the two made the check near-incapable of firing
        # on the commonest case.** Reported on a live page whose ## Entities held 22
        # properly-capitalised names and whose ## Concepts held 7, every one of them
        # lowercase: 7 of 29 is not a majority, so nothing fired, and the page is immutable.
        # That is structural rather than unlucky — an Entities list is people and
        # organisations, which are capitalised by nature, while a Concepts list is common
        # nouns, which is exactly what the model lowercases. So the capitalised list
        # OUTVOTES the lowercased one nearly every time, and "the concepts list is lower
        # case" is the report that shape produces.
        for _sec, _secrows in lookup_list_sections(body):
            _alpha = [r for r in _secrows if any(c.isalpha() for c in r)]
            _lower = [r for r in _alpha if r == r.lower()]
            if not (len(_alpha) >= 2 and len(_lower) * 2 > len(_alpha)):
                continue
            _problems.append(
                f"{len(_lower)} of {len(_alpha)} names in the ## {_sec.title()} "
                f"list are all lowercase: {', '.join(repr(n) for n in _lower[:4])}"
                f"{'…' if len(_lower) > 4 else ''}. Each row becomes a page title in "
                f"Step 5, and this page cannot be edited afterwards, so the form has to be "
                f"right now. Write each name as a human would read it aloud — "
                f"\"Planned Parenthood of California\", not \"planned parenthood of "
                f"california\" — keeping acronyms and proper nouns as they are. A name "
                f"that genuinely is lowercase (bell hooks) is fine; this only triggers "
                f"when most of the list is."
            )

    # The one heading the template says every page of these types keeps. Checking it here
    # is the same bet the source-page check above already paid off on: source pages are
    # the only type whose sections were ever verified, and they use 168 distinct headings
    # across 1,682 pages where entity pages — same model, same schema, no check — use
    # 2,455 across 4,575. An opener is also what the rest of the system reads first, and
    # 736 existing pages do not have one.
    _opener = _OPENER.get(pg_type)
    if _opener:
        _heads = [m.group(1) for m in
                  re.finditer(r"^#{2,6}[ \t]*(\S.*?)[ \t]*$", body, re.MULTILINE)]

        # The two templates' openers leak into each other — the live wiki has Definition on
        # 80 entity pages and Overview on 206 concept pages. When the page carries the OTHER
        # type's opener and not its own, that is not a judgment call, it is one heading with
        # the wrong name on it, and the fix is mechanical. Refusing spent a whole round
        # (observed: 44 messages, 270KB, ~62s) to rename a heading. So rename it and accept
        # the page. Only when it is unambiguous: the wrong opener present, the right one
        # absent, exactly one of them. A page with neither is still refused — there is no
        # section to rename, and writing an Overview that was never drafted is fabrication,
        # not repair.
        _wrong = {"entity": "Definition", "concept": "Overview"}.get(pg_type)
        if (_wrong and not any(_norm_heading(h) == _norm_heading(_opener) for h in _heads)
                and sum(_norm_heading(h) == _norm_heading(_wrong) for h in _heads) == 1):
            def _rename(m, _o=_opener, _w=_wrong):
                return (m.group(1) + _o) if _norm_heading(m.group(2)) == _norm_heading(_w) else m.group(0)
            body = re.sub(r"^(#{2,6}[ \t]*)(\S.*?)[ \t]*$", _rename, body, flags=re.MULTILINE)
            _heads = [_opener if _norm_heading(h) == _norm_heading(_wrong) else h for h in _heads]
            log.info("create_file: %s is %s %s page opening with '%s' — renamed to '%s'",
                     path, "an" if pg_type[0] in "aeiou" else "a", pg_type, _wrong, _opener)

        if not any(_norm_heading(h) == _norm_heading(_opener) for h in _heads):
            _problems.append(
                f"{'An' if pg_type[0] in 'aeiou' else 'A'} {pg_type} page must have a "
                f"'## {_opener}' section, and this one has "
                + (f"only: {', '.join(repr(h) for h in _heads)}." if _heads
                   else "no sections at all.") +
                f" Every {pg_type} page opens with {_opener}: two or three sentences "
                f"saying what the subject is, before anything more specific. Add it as the "
                f"first '## ' heading."
            )


    # Only one source page per ingest session.
    if _subdir == "sources" and _ctx()._current_source_page:
        _problems.append(
            f"A source page ({_ctx()._current_source_page}) was already created this "
            f"session. Each ingest produces exactly one source page.")
    # Entity/concept pages must be created after the source page so sources: is populated.
    # This says nothing about the body, so it is true the moment the call arrives — which
    # is exactly why reporting it alongside the body problems matters rather than after
    # them.
    if _subdir in ("entities", "concepts") and _ctx()._current_inbox_path and not _ctx()._current_source_page:
        _problems.append(
            "Create the source page (wiki/sources/...) first, then create entity/concept "
            "pages. This ensures sources: frontmatter is populated correctly.")

    if _problems:
        if len(_problems) == 1:
            return f"Error: create_file refused — {_problems[0][0].lower()}{_problems[0][1:]}"
        return ("Error: create_file refused — "
                f"{len(_problems)} things need fixing, all of them in one resend:\n\n"
                + "\n\n".join(f"  {i}. {t}" for i, t in enumerate(_problems, 1))
                + "\n\nFix all of them and call create_file once more.")

    if _subdir in ("entities", "concepts", "synthesis"):
        # Always derive sources from the current session source page; ignore LLM-supplied value.
        sources = [_ctx()._current_source_page] if _ctx()._current_source_page else []
    _missing_sources = _subdir in ("entities", "concepts", "synthesis") and not sources

    today = datetime.date.today().isoformat()
    created = today
    raw_source = ""

    if pg_type == "source" and not raw_source:
        raw_source = _ctx()._current_inbox_path

    tags_line = render_tags_line(tags)
    # fm_quote, not '"{...}"': an unescaped value carrying a double quote produced
    # invalid YAML, and the readers then disagreed about what the title was.
    src_str = ", ".join(fm_quote(s) for s in (sources if isinstance(sources, list) else [sources]) if s is not None)
    url_line = f'url: {fm_quote(url)}\n' if url else ""
    raw_source_line = f'raw_source: {fm_quote(raw_source)}\n' if raw_source else ""
    frontmatter = (
        f'---\ntitle: {fm_quote(title)}\ntype: {pg_type}\n{tags_line}\n'
        f'created: {created}\nupdated: {today}\nsources: [{src_str}]\n{url_line}{raw_source_line}---\n\n'
    )
    body_text = body.lstrip("\n")
    # Strip frontmatter the LLM accidentally included in body (would produce a duplicate --- block).
    if body_text.startswith("---"):
        _fm_strip = re.match(r'^---\s*\n.*?\n---\s*\n', body_text, re.DOTALL)
        if _fm_strip:
            body_text = body_text[_fm_strip.end():]
    # The page's own heading. Written here rather than asked of the model: create_file
    # already knows the title, so requiring it in `body` would be a rule to remember and a
    # refusal to spend when it is forgotten, for a line that is entirely derivable.
    body_text = ensure_h1(body_text, title)
    if _missing_sources:
        body_text = ("<!-- WARNING: no sources cited — update sources: frontmatter -->\n\n"
                     + body_text)
    content = frontmatter + _strip_broken_wiki_links(body_text, p)
    content = normalize_timeline(content)
    # A source page is written once and is immutable afterwards, so its lookup lists are
    # ordered here or never. (heal_pages covers the ones written before this existed.)
    content = sort_lookup_lists(content)
    content = _inject_sources_section(content, p)
    _mkdir_inheriting(p.parent)
    assert not p.exists(), f"create_file invariant violated: {path} must not exist before write"
    _atomic_write(p, content)
    assert p.exists(), f"create_file invariant violated: {path} must exist after write"
    _autolink_now(p)

    wiki_rel = str(p.relative_to(WIKI_DIR))
    if wiki_rel not in _ctx()._session_entity_pages:
        _ctx()._session_entity_pages.append(wiki_rel)

    # A page this session just wrote counts as read. The read-before-write guards exist so
    # a rewrite cannot discard text the agent has not seen — and there is no text here it
    # has not seen, it authored every character. Without this, update_section on a page
    # created moments earlier was refused with "you had not read 'Overview' in this
    # session", which is unanswerable advice about the agent's own work. Recorded after
    # the autolink above, so the coverage figure matches what is actually on disk.
    _final = p.read_text(encoding="utf-8", errors="replace")
    _body_len = len(_strip_system_fm_fields(_final))
    _ctx()._session_read_pages.add(wiki_rel)
    _cov = _ctx()._session_read_coverage
    _cov[wiki_rel] = max(_cov.get(wiki_rel, 0), _body_len)
    _ctx()._session_read_sections.update(
        (wiki_rel, h) for h in _sections_fully_shown(_final, True))

    action = "Created"
    suffix = " — WARNING: no sources cited, update sources: frontmatter before calling done()" if _missing_sources else ""
    _next = ""
    if _subdir == "sources":
        _ctx()._current_source_page = str(p.relative_to(WIKI_DIR))
        # Hand back the lookup for this page's own ## Entities / ## Concepts lists.
        #
        # Those names are the ingest's committed worklist — done() refuses until every one
        # has a page — and looking them up is unavoidably the next step, so charging a
        # round for it buys nothing.
        #
        # The sharper reason, from a real log: an agent DID call lookup_titles first, with
        # seven names, and was told in so many words that "Patrick Lennox" had no page and
        # not to read_file it. Two rounds later it read_file'd it anyway. The source page
        # it wrote in between listed TEN names — the lookup had been taken before the page
        # existed, so it covered a guess, and when the agent went back to work the list it
        # worked the page's list, which the lookup did not correspond to.
        #
        # So an early lookup is over the wrong set by construction. This one is over the
        # committed list, produced at the moment that list comes into existence, in the
        # same message. That is a different thing from saving a round, though it saves one
        # too.
        #
        # This is the same content lookup_titles would return, from the same function, so
        # the two cannot disagree — including the per-page read route, which is what stops
        # the blind read_file. About 1.6KB for ten names, and it is context the agent would
        # have fetched on the next round regardless.
        _names = _listed_names(_ctx())
        if _names:
            _next = ("\n\nThe names this source page lists are your worklist — done() "
                     "refuses until each one has a page. Looked up for you, so you do not "
                     "need to call lookup_titles for them:\n\n"
                     + _lookup_titles({"names": _names}))
    return f"{action} {path} ({len(content)} bytes){suffix}{_next}"


def _validate_ingest(args: dict) -> str:
    """
    Run all self-check steps for a completed ingest:
    - Frontmatter completeness on all new/touched pages
    - Broken internal links
    - Pages missing from index
    Returns a structured pass/fail report.
    """
    import re

    source_slug = args.get("source_slug", "")
    # The comment here used to read "full wiki scan is safe — files are small", and it
    # was true when it was written. At 13,000 pages this pass measures **7.3 seconds**,
    # it runs after EVERY article, and the docstring above already claims it checks
    # "all new/touched pages" — so the code and its own description had drifted apart,
    # and the expensive one won.
    #
    # Scoped to what the ingest wrote. That is the right scope for validating an INGEST:
    # this run can only have introduced a broken link or a missing field on a page it
    # touched. Damage from anywhere else is a SWEEP's job, which `/wiki/lint` already
    # does and which still sees the whole wiki — `only` absent means scan everything, so
    # lint and startup are unchanged.
    only = args.get("paths")
    if only is None and not args.get("full"):
        only = session_touched_pages() or None
    all_pages = [Path(p) for p in only] if only else list(wiki_pages())
    index_text = (WIKI_DIR / "index.md").read_text(encoding="utf-8") if (WIKI_DIR / "index.md").exists() else ""

    required_fields = {"title", "type", "tags", "created", "updated", "sources"}
    broken_links, missing_fm, not_indexed = [], [], []

    for f in all_pages:
        if f.name in ("index.md", "log.md", "reading-list.md", "tasks.md", "tasks-archive.md"):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # Check frontmatter
        fm_match = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
        if fm_match:
            fm_keys = {line.split(":", 1)[0].strip() for line in fm_match.group(1).splitlines() if ":" in line}
            missing = required_fields - fm_keys
            if missing:
                missing_fm.append(f"{f.relative_to(WIKI_DIR)}: missing {', '.join(sorted(missing))}")
        else:
            missing_fm.append(f"{f.relative_to(WIKI_DIR)}: no frontmatter")

        # Check internal links. Any absolute URI (a scheme prefix like http:, mailto:,
        # about:, chrome:) is not a relative wiki path and must not be resolved as one —
        # it's either a working external link, or a junk link repair_links.py's
        # junk-scheme pass strips separately. Only report links that look like they were
        # meant to resolve inside wiki/ and don't.
        for link_text, link_path in re.findall(r'\[([^\]]+)\]\(([^)]+)\)', text):
            if link_path.startswith("#") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link_path):
                continue
            target = (f.parent / link_path).resolve()
            if not target.exists():
                broken_links.append(f"{f.relative_to(WIKI_DIR)}: [{link_text}]({link_path})")

        # Check index coverage (skip operational files at wiki root)
        if f.parent != WIKI_DIR:
            rel = str(f.relative_to(WIKI_DIR))
            if rel not in index_text:
                not_indexed.append(rel)

    lines = ["## Ingest Validation Report\n"]
    ok = True

    if broken_links:
        ok = False
        lines.append(f"### ❌ Broken links ({len(broken_links)})")
        lines.extend(f"  - {b}" for b in broken_links[:20])
    else:
        lines.append("### ✓ No broken links")

    if missing_fm:
        ok = False
        lines.append(f"\n### ❌ Missing frontmatter fields ({len(missing_fm)})")
        lines.extend(f"  - {m}" for m in missing_fm[:20])
    else:
        lines.append("### ✓ All frontmatter complete")

    if not_indexed:
        ok = False
        lines.append(f"\n### ❌ Pages not in index ({len(not_indexed)})")
        lines.extend(f"  - {p}" for p in not_indexed[:20])
        lines.append("  → Fix: index is rebuilt automatically at end of wikification")
    else:
        lines.append("### ✓ All pages in index")

    lines.append(f"\n**{'PASS' if ok else 'FAIL'}** — {len(all_pages)} pages checked.")
    return "\n".join(lines)


TOOL_FNS = {
    # Use .get() throughout: a missing key must come back as a tool-level error the LLM
    # can correct, never a KeyError that unwinds the whole agent loop.
    # offset defaults to the -1 sentinel, not 0: "no offset given" and "offset 0" are
    # different requests — the first gets an outline for an over-limit wiki page, the
    # second pages. int(x or 0) collapsed them, since 0 is falsy.
    "read_file":       lambda a: _read_file(
        a.get("path", ""),
        int(a["offset"]) if str(a.get("offset", "")).strip() not in ("", "None") else -1),
    "update_file":      lambda a: _update_file(a.get("path", ""), a.get("content", ""),
                                               str(a.get("allow_shrink", "")).lower() in ("true", "1", "yes")),
    "read_section":     _read_section,
    "update_section":   _update_section,
    "replace_text":     _replace_text,
    "append_section":   _append_section,
    "add_timeline_entry": _add_timeline_entry,
    "list_dir":         lambda a: _list_dir(a.get("directory", "")),
    "fetch_url":        lambda a: _fetch_url(a.get("url", "")),

    "lookup_titles":    _lookup_titles,
    "search_wiki":      _search_wiki,
    "search_raw":       _search_raw,
    "create_file":      _create_file,

    "done":             _done,
}

TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name":        "read_file",
            "description": (
                "Read any file in the repository (wiki pages, raw sources, CLAUDE.md, etc.). "
                "Large files are truncated; the truncation message tells you the total size and "
                "the next offset to use. Call again with offset=N to read subsequent pages."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":   {"type": "string",  "description": "Path relative to repo root"},
                    "offset": {"type": "integer", "description": (
                                    "Character offset to start reading from. Omit it — the default "
                                    "returns an outline for an over-large wiki page, which is what "
                                    "an ingest needs. Pass it only to page deliberately through a "
                                    "whole page, which only a regenerate requires; start at 0."
                                )},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "read_section",
            "description": (
                "Return one section of a wiki page. Use with update_section to revise a "
                "single section of a page too large to read or rewrite in full."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":    {"type": "string", "description": "e.g. wiki/entities/donald-trump.md"},
                    "section": {"type": "string", "description": 'Heading, e.g. "Positions"'},
                },
                "required": ["path", "section"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "update_section",
            "description": (
                "Rewrite one section of a page, merging new information into the text already "
                "there. THIS IS THE PREFERRED WAY to fold a source into an existing page: it "
                "produces a synthesis rather than a running list, and unlike update_file it "
                "stays within limits no matter how large the page has grown. Read the section "
                "first (read_section), then send back THAT ONE SECTION'S BODY with the new "
                "information merged in. Not the page — one section."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":    {"type": "string", "description": "e.g. wiki/entities/donald-trump.md"},
                    "section": {"type": "string", "description": 'Heading to rewrite, e.g. "Positions"'},
                    "content": {"type": "string",
                                "description": "ONLY the text that goes under this one heading. Do NOT include the "
                                               "heading line itself, any other section, or ## Sources. Example: for "
                                               'section "Overview", send just the Overview paragraphs — not '
                                               '"## Overview", and not the sections that follow it. '
                                               "Plain text, no links."},
                    "allow_shrink": {"type": "boolean",
                                "description": "Only for a deliberate reorganization. Normally a rewrite that "
                                               "cuts a section by more than 40% is refused, because that is what "
                                               "an accidental condensation looks like. Set true when you are "
                                               "MOVING text to another section — and write it to its new home "
                                               "first, or it is lost."},
                },
                "required": ["path", "section", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "replace_text",
            "description": (
                "Replace one exactly-quoted passage on a page. Use this when a section is too "
                "long to re-emit in full — quote the sentence or bullet you are changing and "
                "send its replacement, instead of resending the whole section. Merges in "
                "place, so unlike append_section it keeps the page a synthesis. The quote must "
                "appear exactly once: read_section first and copy from what it returns. "
                "Whitespace and [links](...) are ignored when matching."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":     {"type": "string", "description": "e.g. wiki/entities/donald-trump.md"},
                    "old_text": {"type": "string",
                                 "description": "Passage quoted from the page. Must match exactly one place — "
                                                "include the neighbouring sentence if it would otherwise be ambiguous."},
                    "new_text": {"type": "string",
                                 "description": "What replaces it — the same passage with the new information "
                                                'merged in. "" deletes the passage.'},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "append_section",
            "description": (
                "Add text to a page under a heading, creating the heading if absent. To fold a "
                "source into a section that already has content, use update_section instead — "
                "appending accumulates paragraphs where the wiki wants a synthesis. Create a "
                "new section only for a recurring theme substantial enough to stand on its own "
                "('Legal Proceedings', 'Technical Characteristics'). NEVER name a section after "
                "a source, a date, or a single event ('2026 Tariff Announcement', 'Wired Article "
                "Findings') — a one-off fact belongs inside an existing thematic section."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":    {"type": "string",
                                "description": "Page to append to, e.g. wiki/entities/donald-trump.md"},
                    "section": {"type": "string",
                                "description": "Heading to append under, e.g. \"Positions\". Created if absent."},
                    "text":    {"type": "string",
                                "description": "Markdown to add — usually a paragraph or a few bullets. Plain text, no links."},
                },
                "required": ["path", "section", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "add_timeline_entry",
            "description": (
                "Add one dated entry to a page's ## Timeline, for a story that unfolds across "
                "several sources over time — an outbreak, an election, a trial, an "
                "investigation. Use this INSTEAD of creating a section named after a date or a "
                "single event, which is refused. The entry is inserted in chronological "
                "position, so sources ingested out of order still produce a correct timeline; "
                "you do not need to find the right place yourself. One sentence of plain prose "
                "per entry, no links. Revise the page's ## Overview separately so it still "
                "reads as the current state of the story."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path": {"type": "string",
                             "description": "The event's page, e.g. wiki/entities/pennsylvania-measles-outbreak.md"},
                    "date": {"type": "string",
                             "description": "When it happened: YYYY-MM-DD, or YYYY-MM / YYYY if the source is vaguer. "
                                            "The date of the event, not the date of the article reporting it."},
                    "text": {"type": "string",
                             "description": "What happened, in one sentence. Plain text, no links, no date — the date is the 'date' argument."},
                },
                "required": ["path", "date", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "update_file",
            "description": "Update an existing wiki page. You MUST call read_file on the page first — update_file will be refused if you have not read it this session. Requires the complete file content. Fails if the file does not exist — use create_file for new pages.",
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":    {"type": "string", "description": "Path relative to repo root, must be inside wiki/"},
                    "content": {"type": "string", "description": "Complete file content"},
                    "allow_shrink": {"type": "boolean",
                                     "description": "Set true ONLY for a deliberate rewrite that is meant to be much shorter — a Regenerate, or consolidating redundancy on request. Normally omit: a large reduction during an ingest means content was lost."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "list_dir",
            "description": "List files and subdirectories in a directory.",
            "parameters":  {
                "type": "object",
                "properties": {"directory": {"type": "string", "description": "Directory path relative to repo root"}},
                "required": ["directory"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "fetch_url",
            "description": "Fetch a web page or URL and return its text content. Use for ingesting articles from URLs.",
            "parameters":  {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "Full URL to fetch"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "done",
            "description": (
                "Signal that you have finished ALL your work for this task. "
                "You MUST call this tool when your task is complete — do not simply stop responding. "
                "Provide a concise summary of what you accomplished. "
                "Set ingested=true ONLY if you successfully created a new wiki source page during this session. "
                "Set ingested=false if the source file contained fetch_failed:true, had no readable content, "
                "or if you could not create a meaningful wiki page."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "summary": {
                        "type":        "string",
                        "description": "What you accomplished — files created/updated, actions taken.",
                    },
                    "ingested": {
                        "type":        "boolean",
                        "description": "Optional. True if a wiki source page was created for the raw file this session. Derived automatically when you omit it, so forgetting it costs nothing; set it false only to assert the opposite, e.g. the raw file had fetch_failed:true or contained no article content.",
                    },
                },
                "required": ["summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "lookup_titles",
            "description": (
                "Check which of a set of names already have wiki pages. Pass EVERY entity and "
                "concept name from the source in a single call — this is the correct and only "
                "way to answer 'does a page for X already exist?'. Matching is exact on page "
                "titles and their aliases, and covers the entire wiki. Returns EXISTS with the "
                "page path, or NO PAGE, for each name. Do not use search_wiki for existence "
                "checks, and do not call this once per name — batch them."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "names": {
                        "type":        "array",
                        "items":       {"type": "string"},
                        "description": "All entity/concept names to check, e.g. [\"Mark Carney\", \"Canada\", \"Tariff\"].",
                    },
                },
                "required": ["names"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "search_wiki",
            "description": (
                "Full-text keyword search across wiki pages. Returns matching page titles, paths, "
                "and a snippet of the matching line. Use this to find which pages MENTION a term — "
                "NOT to check whether a page exists (use lookup_titles for that). "
                "By default excludes wiki/sources/ pages "
                "(use 'in:sources' scope token to search sources explicitly, e.g. 'california in:sources'). "
                "Use 'tag:<tagname>' to filter by tag (e.g. 'tag:trump-administration' or "
                "'immigration tag:trump-administration')."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "query": {
                        "type":        "string",
                        "description": "One or more keywords to search for (space-separated, AND logic — all keywords must appear in the page).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "search_raw",
            "description": (
                "Keyword search across all raw source files in raw/. Returns filename, "
                "original URL, and a snippet of the matching line. Use this to find raw "
                "sources that mention a person, topic, or event — especially useful when "
                "retroactively reviewing old articles for a newly prominent entity."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "query": {
                        "type":        "string",
                        "description": "One or more keywords to search for (space-separated, AND logic — all keywords must appear in the file).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name":        "create_file",
            "description": (
                "Write a new wiki page with auto-populated frontmatter (created/updated dates "
                "filled automatically). Preferred over update_file for new wiki pages — "
                "eliminates frontmatter errors. Pass the page body without frontmatter."
            ),
            "parameters":  {
                "type": "object",
                "properties": {
                    "path":    {"type": "string", "description": "Repo-relative path, e.g. wiki/entities/jane-smith.md"},
                    "title":   {"type": "string", "description": "Human-readable title (Title Case)"},
                    "type":    {"type": "string", "description": "Page type: source | entity | concept | synthesis"},
                    "tags":    {"type": "array",  "items": {"type": "string"}, "description": "List of lowercase hyphenated tags"},
                    "body":    {"type": "string", "description": "Full page body content (no frontmatter — that is added automatically)"},
                    "url":     {"type": "string", "description": "Original article URL. Source pages only — omit for entity/concept/synthesis pages."},
                },
                "required": ["path", "title", "type", "body"],
            },
        },
    },
]

# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------

def system_prompt() -> str:
    schema_path = REPO_ROOT / "LOBOTOMY.md"
    if not schema_path.exists():
        schema_path = REPO_ROOT / "CLAUDE.md"  # fallback during transition
    base = schema_path.read_text(encoding="utf-8")
    return (
        base
        + "\n\n---\n\n"
        "## Tool quick-reference\n\n"
        "| Tool | When to use |\n"
        "|------|-------------|\n"
        "| read_file | Read any repo file. Raw sources truncated at 60k chars. A wiki page over 20k chars comes back as an OUTLINE — section names, sizes and openings — not its text; use read_section for the section you are changing. |\n"
        "| update_file | Update an existing wiki page (must already exist; raw/ is blocked). **Must read_file first** — refused otherwise. |\n"
        "| create_file | **Preferred** for new wiki pages — auto-fills frontmatter dates. |\n"
        "| search_wiki | Check if an entity/concept page exists before creating one. Supports scope tokens: 'in:sources', 'in:entities', 'in:concepts'. Supports tag filter: 'tag:<tagname>' (e.g. 'tag:trump-administration'). |\n"
        "| search_raw | Search raw source files by keyword — use when retroactively reviewing old articles for a newly prominent entity. |\n"
        "| update_section | Rewrite one section, merging new material into what is there. Pass allow_shrink=true ONLY when deliberately moving text to another section — write the destination first. |\n"
        "| add_timeline_entry | Add one dated entry to an event page's ## Timeline. Inserted in chronological position, so out-of-order ingests still come out right. Use this instead of a section named after a date. |\n"
        "| list_dir | List directory contents. |\n"
        "| fetch_url | Fetch a web page for inbox processing. |\n"
        "| done | **Required** — signal task complete. Never stop without calling done(). |\n\n"
        "Exception: purely conversational replies need no tool use and no done() call."
    )


def _collect_tags() -> list[str]:
    """Return a sorted deduplicated list of all tags currently in the wiki."""
    import re as _re
    seen: set[str] = set()
    for subdir in ("entities", "concepts", "synthesis", "sources"):
        d = WIKI_DIR / subdir
        if not d.is_dir():
            continue
        for f in d.glob("*.md"):
            if f.name == "index.md":
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = _re.match(r"^---\s*\n(.*?)\n---", text, _re.DOTALL)
            if not m:
                continue
            for line in m.group(1).splitlines():
                if line.startswith("tags:"):
                    # Canonical, so a tag that reached disk wrapped in backticks cannot be
                    # served back to the next ingest as a tag to prefer.
                    seen.update(parse_tags_line(line))
    return sorted(seen)


def orientation_message() -> str:
    import datetime
    today = datetime.date.today().isoformat()
    snippets = [f"Today's date: {today}"]

    # The page catalog is deliberately NOT injected here. At a few thousand pages it ran
    # to ~130k tokens per request, which dominated context and burned the provider's rate
    # limit on every round. Use the lookup_titles tool instead — one batched call answers
    # "which of these already exist?" exactly, including aliases, at negligible cost.
    counts = []
    for subdir in ("sources", "entities", "concepts", "synthesis"):
        d = WIKI_DIR / subdir
        if d.is_dir():
            n = sum(1 for f in d.glob("*.md") if f.name != "index.md")
            if n:
                counts.append(f"{n} {subdir}")
    snippets.append(
        "## Wiki size\n"
        + (", ".join(counts) if counts else "empty wiki")
        + "\n\nThe page catalog is not listed here — it is too large. To find out whether "
          "pages already exist, call `lookup_titles` with all the names you care about in "
          "one call."
    )

    # Utility tags are filtered HERE rather than in `_collect_tags`, because the tag pages
    # and `/wiki/tags` must still show them — this is the one place the list is handed to
    # the model as a vocabulary to copy from.
    tags = [t for t in _collect_tags() if not is_utility_tag(t)]
    if tags:
        snippets.append(
            "## Existing tags in this wiki\n"
            "Prefer tags from this list where appropriate. "
            "Introduce a new tag only if none of the existing ones fit.\n\n"
            + ", ".join(tags)
        )
    return "Current wiki state:\n\n" + "\n\n".join(snippets)

# ---------------------------------------------------------------------------
# API error classification & rate limiting
# ---------------------------------------------------------------------------

def _max_retries() -> int:
    return cfg_int("llm", "max_retries", default=6)


def _retry_poll_interval() -> int:
    return cfg_int("llm", "retry_poll_interval", default=300)


def _daily_quota_poll_interval() -> int:
    """Seconds between retries once a per-day quota is confirmed exhausted.

    Deliberately much coarser than the normal retry ladder or retry_poll_interval: a
    daily quota resets on its own schedule, hours away, so retrying every 60s or even
    every 5 minutes (the retry_poll_interval default) accomplishes nothing but log spam
    and API calls that fail identically. 30 minutes means at most ~48 wasted calls over
    a full day, while still resuming within 30 minutes of whenever it actually resets.
    """
    return cfg_int("llm", "daily_quota_poll_interval", default=1800)


# ---------------------------------------------------------------------------
# Model fallback chain
#
# Free-tier quotas are per-model: hitting the per-minute or per-day limit on
# gemini-3.5-flash-lite says nothing about gemini-3.1-flash-lite's budget. So on a 429
# the useful move is not only to wait — it is to reissue the same request against a
# lower-tier model immediately, and only wait once every model in the chain is spent.
#
# Cooldowns exist because a model that just returned 429 will almost certainly return 429
# again on the next round, and each of those wasted calls costs a request against the RPM
# pacer and a round-trip of latency. Once a model 429s it is skipped for a while: briefly
# for a per-minute limit, and for the coarse daily-quota interval when the body names a
# PerDay quota. Nothing is sticky beyond that window — the primary is tried first again
# as soon as its cooldown lapses, so the chain self-heals without any manual switch back.
# ---------------------------------------------------------------------------

_model_cooldowns: "dict[str, tuple[float, bool]]" = {}  # model -> (expiry monotonic, was_daily)
_model_cooldown_lock = threading.Lock()


def _model_chain(primary: str) -> list:
    """The models to try, in order: the configured model, then its fallbacks."""
    chain = [primary] if primary else []
    fallbacks = cfg_provider(cfg_active_provider()).get("fallback_models", [])
    if isinstance(fallbacks, list):
        for m in fallbacks:
            m = str(m).strip()
            if m and m not in chain:
                chain.append(m)
    return chain


def _cool_model(model: str, exc: "_LLMError") -> None:
    """Stop sending to `model` for a while after it rate-limited."""
    if exc.long_backoff:
        secs, daily = float(_daily_quota_poll_interval()), True
    else:
        secs, daily = float(exc.retry_after or 60.0), False
    with _model_cooldown_lock:
        _model_cooldowns[model] = (time.monotonic() + secs, daily)
    log.warning("model %s rate limited — skipping it for %ds%s",
                model, int(secs), " (daily quota)" if daily else "")


def _model_cooling(model: str) -> "tuple[bool, bool]":
    """(still cooling, cooldown was for a daily quota)."""
    with _model_cooldown_lock:
        entry = _model_cooldowns.get(model)
        if not entry:
            return False, False
        expiry, daily = entry
        if time.monotonic() >= expiry:
            del _model_cooldowns[model]
            return False, False
        return True, daily


def _model_cooldown_left(model: str) -> "tuple[int, bool]":
    """(seconds remaining, was for a daily quota). (0, False) when not cooling."""
    with _model_cooldown_lock:
        entry = _model_cooldowns.get(model)
        if not entry:
            return 0, False
        expiry, daily = entry
        return max(0, int(expiry - time.monotonic())), daily


def _post_with_fallback(client: dict, payload: dict, primary: str) -> "tuple[dict, str]":
    """POST `payload`, trying each model in the chain until one is not rate limited.

    Returns (response, model_that_answered). Raises the last _LLMError if every model is
    rate limited or cooling, so the caller's existing backoff ladder handles the wait —
    with long_backoff set only when every model is out on a daily quota, since a shorter
    per-minute cooldown elsewhere in the chain means there is something worth retrying
    soon. Non-rate-limit errors propagate immediately: they are provider-wide, and
    walking the chain would just repeat the same failure N times.
    """
    chain = _model_chain(primary)
    last_exc = None
    all_daily = True
    for model in chain:
        cooling, was_daily = _model_cooling(model)
        if cooling:
            all_daily = all_daily and was_daily
            continue
        attempt_payload = dict(payload)
        attempt_payload["model"] = model
        try:
            result = _llm_post(client["endpoint"], client["api_key"], attempt_payload)
            if model != chain[0]:
                # Say WHICH quota and for how long. "unavailable" is the same word for
                # two situations that call for opposite responses: a per-minute limit is
                # what slowing down protects you from, and a per-day one is a fixed count
                # that throttling cannot preserve — running at max_rpm 1 for an hour
                # spends exactly as much of a daily budget as running flat out. Without
                # this line the log cannot tell you which one you are paying for.
                _left, _daily = _model_cooldown_left(chain[0])
                log.warning(
                    "served by fallback model %s — primary %s rate limited on a %s quota%s",
                    model, chain[0], "per-DAY" if _daily else "per-minute",
                    f", retried in {_left}s" if _left else ", cooldown lapsed")
            return result, model
        except _LLMError as e:
            if not e.rate_limited:
                raise
            _cool_model(model, e)
            all_daily = all_daily and e.long_backoff
            last_exc = e
    if last_exc is None:
        # Every model was already cooling — nothing was actually sent. Synthesize the
        # error the caller expects so its backoff ladder runs as it would on a real 429.
        last_exc = _LLMError(
            f"All models rate limited ({', '.join(chain)}) — waiting for quota to reset.",
            retryable=True, rate_limited=True, long_backoff=all_daily,
        )
    elif len(chain) > 1:
        last_exc.long_backoff = all_daily
    raise last_exc


def _rpm_max() -> int:
    return cfg_int("llm", "max_rpm", default=0)  # 0 = disabled


def _record_request() -> None:
    with _rpm_lock:
        _request_times.append(time.monotonic())


def _rpm_wait_sync() -> None:
    """Block (non-streaming) until we're under the configured RPM limit."""
    limit = _rpm_max()
    if not limit:
        return
    while True:
        with _rpm_lock:
            cutoff = time.monotonic() - 60.0
            while _request_times and _request_times[0] < cutoff:
                _request_times.popleft()
            if len(_request_times) < limit:
                return
        time.sleep(5)


def _rpm_wait_streaming():
    """Generator: yields a rate-limit event once then sleeps 5s chunks until under limit."""
    limit = _rpm_max()
    if not limit:
        return
    notified = False
    while True:
        with _rpm_lock:
            cutoff = time.monotonic() - 60.0
            while _request_times and _request_times[0] < cutoff:
                _request_times.popleft()
            if len(_request_times) < limit:
                return
        if not notified:
            yield json.dumps({"type": "retrying", "attempt": 0, "delay": 5, "max": 0,
                              "msg": "Pacing requests — waiting for next window…"}) + "\n"
            notified = True
        time.sleep(5)


def _retry_event(attempt: int, delay: float, max_r: int, exc) -> dict:
    """The `retrying` event phase 1 emits, with the words the situation deserves.

    A function rather than a dict literal inside the loop so it can be CALLED by a test.
    The first version of that test grepped the source for `long_backoff` in a window
    around the yield — and matched the comment EXPLAINING the bug, so `mutate.py`
    deleted the branch and the test passed. That trap is already written down twice in
    CLAUDE.md; this is the third time.

    "AI busy — retrying in 1800s" is the right words for a 60s blip and the wrong ones
    for a spent daily quota: it reads as a hiccup and means ~30 hours of phase 1 before
    the indefinite poll even begins. The two call for opposite responses — wait, or stop
    and come back tomorrow — which is why the fallback LOG warning already names the
    quota. Only the line the user actually reads never learned it.
    """
    evt = {"type": "retrying", "attempt": attempt, "delay": int(delay), "max": max_r}
    if isinstance(exc, _LLMError) and exc.long_backoff:
        evt["msg"] = (f"Daily quota spent on every model — not a busy server. "
                      f"Retrying in {int(delay)}s (attempt {attempt}/{max_r}); "
                      f"it will not recover until the quota resets.")
    return evt


def _retry_delay(attempt: int, exc) -> float:
    """Seconds to wait before retry (1-based attempt). Respects Retry-After header."""
    if isinstance(exc, _LLMError) and exc.long_backoff:
        return float(_daily_quota_poll_interval())
    ladder = [60, 60, 60, 60]
    delay = float(ladder[min(attempt - 1, len(ladder) - 1)])
    if isinstance(exc, _LLMError) and exc.retry_after:
        delay = max(delay, exc.retry_after)
    return delay


def _is_retryable(exc) -> bool:
    return isinstance(exc, _LLMError) and exc.retryable


def _error_message(exc) -> str:
    return str(exc)


# ---------------------------------------------------------------------------
# Agentic loops
# ---------------------------------------------------------------------------

def _create(client: dict, messages: list, system: str) -> dict:
    """Non-streaming create with two-phase retry and RPM awareness."""
    provider_name = cfg_active_provider()
    p = cfg_provider(provider_name)
    model = p.get("model") or cfg_get("llm", "model") or PROVIDERS.get(provider_name, PROVIDERS["openai"])["default_model"]
    payload = {
        "model":      model,
        "messages":   [{"role": "system", "content": system}] + messages,
        "tools":      TOOL_DEFS,
        "max_tokens": cfg_int("llm", "max_tokens", default=16384),
    }
    max_r = _max_retries()
    poll  = _retry_poll_interval()
    last_exc = None  # carried into phase 2 to decide its first sleep; updated every attempt

    # Phase 1: exponential backoff
    for attempt in range(max_r + 1):
        _rpm_wait_sync()
        try:
            result, _served_by = _post_with_fallback(client, payload, model)
            _record_request()
            return result
        except Exception as e:
            if not _is_retryable(e):
                raise
            last_exc = e
            if attempt < max_r:
                time.sleep(_retry_delay(attempt + 1, e))

    # Phase 2: poll until provider recovers. A daily-quota error uses the coarser
    # long-backoff interval instead of retry_poll_interval — see _daily_quota_poll_interval.
    while True:
        delay = (_daily_quota_poll_interval()
                 if isinstance(last_exc, _LLMError) and last_exc.long_backoff else poll)
        time.sleep(delay)
        _rpm_wait_sync()
        try:
            result, _served_by = _post_with_fallback(client, payload, model)
            _record_request()
            return result
        except Exception as e:
            if not _is_retryable(e):
                raise
            last_exc = e


def run_agent_turn(client: dict, model: str, messages: list, system: str) -> list:
    """Run one user turn to completion (no streaming). Returns updated messages."""
    _round = 0
    while True:
        _round += 1
        log.debug("run_agent_turn round %d: %d messages", _round, len(messages) + 1)
        resp = _create(client, messages, system)
        _inter_delay = cfg_int("llm", "inter_request_delay", 0)
        if _inter_delay > 0:
            time.sleep(_inter_delay)
        try:
            msg = resp["choices"][0]["message"]
            # finish_reason "length" means the model hit max_tokens mid-response. On a
            # whole-file update_file that usually truncates the tool-call JSON into a
            # parse error with no obvious cause, so name the real reason in the log.
            if (resp["choices"][0].get("finish_reason") or "") == "length":
                log.warning("LLM response hit max_tokens (finish_reason=length) — output was "
                            "cut off. If this is an update_file on a large page, the page has "
                            "outgrown a single-response rewrite.")
        except (KeyError, IndexError) as e:
            log.error("Malformed LLM response: %s  raw=%s", e, str(resp)[:500])
            raise _LLMError(f"Malformed response from LLM: {e}")

        content    = msg.get("content") or ""
        tool_calls = msg.get("tool_calls") or []

        if not content and not tool_calls:
            log.error("LLM returned empty response (round %d) — did not call done()", _round)
            raise _LLMError("LLM returned an empty response without calling done(). Check model config or try again.")

        stored: dict = {"role": "assistant"}
        if tool_calls:
            # Pass through raw tool_calls unchanged — Gemini thinking mode attaches
            # a thought_signature to each call that must be echoed back verbatim.
            # Do NOT store content alongside tool_calls: Gemini's OpenAI-compatible
            # layer may split a message with both into two separate model turns,
            # putting the text turn before the function-call turn, which violates
            # Gemini's ordering rules and causes a 400 error on subsequent calls.
            stored["tool_calls"] = tool_calls
        else:
            stored["content"] = content
        messages.append(stored)

        if not tool_calls:
            break

        for i, tc in enumerate(tool_calls):
            fn_name = (tc.get("function") or {}).get("name") or ""
            # Strip hallucinated "api:" prefix (Gemini OpenAI-compat quirk)
            if fn_name not in TOOL_FNS and fn_name.startswith("api:"):
                fn_name = fn_name[4:]
            # Tolerate LLM hallucinating scope tokens in the tool name
            # e.g. "search_wiki in:sources" → tool=search_wiki, query prepended with "in:sources"
            _scope_in_name = ""
            if fn_name not in TOOL_FNS and " " in fn_name:
                _base, _rest = fn_name.split(" ", 1)
                if _base in TOOL_FNS:
                    fn_name = _base
                    _scope_in_name = _rest
            fn = TOOL_FNS.get(fn_name)
            try:
                args   = parse_tool_args(tc)
                if _scope_in_name and "query" in args:
                    args["query"] = args["query"] + " " + _scope_in_name
                elif _scope_in_name:
                    args["query"] = _scope_in_name
                # Before the call, for the same reason as the streaming loop: a tool
                # that blocks otherwise leaves no trace of which one it was.
                log.debug("Tool call: %s  arg=%s", fn_name or "(unknown)",
                          str(list(args.values())[:1])[:60])
                result = _call_tool(fn_name, fn, args)
            except json.JSONDecodeError as e:
                result = f"Error: malformed tool arguments: {e}"
            except Exception as e:
                # A malformed tool call must not unwind the agent loop and lose the whole
                # ingest. Report it back so the LLM can correct and continue.
                log.error("Tool %s raised %s: %s", fn_name or "(unknown)",
                          type(e).__name__, e, exc_info=True)
                result = f"Error: {type(e).__name__}: {e}"
            result_preview = str(result)[:200].replace("\n", " ") if isinstance(result, str) else str(result)[:200]
            _preview = tool_arg_preview(fn_name, args)
            log.debug("Tool result [%s] %s: %s", fn_name or "(unknown)", _preview[:60], result_preview)
            if fn_name in _PAGE_WRITE_TOOLS and not result_preview.lower().startswith("error"):
                _prog = _ingest_progress()
                if _prog:
                    log.info("%s", _prog)
            # Record for log entry — skip done() itself
            if fn_name != "done":
                ok = not (isinstance(result, str) and result.lower().startswith("error"))
                _ctx()._session_tool_calls.append((fn_name, str(list(args.values())[:1])[:80].strip("[]'\""),
                                                   ok, _failure_reason(result, ok)))

            # done() ends the loop — return immediately without sending it back to the LLM.
            if isinstance(result, str) and result.startswith(_DONE_SENTINEL):
                payload = result[len(_DONE_SENTINEL):]
                ingested_flag, _, summary = payload.partition("|")
                log.info("Agent called done() in round %d (ingested=%s): %s", _round, ingested_flag, summary[:120])
                _post_process_session()
                _auto_write_log_entry()
                # Append placeholder responses for any unexecuted tool calls in this batch
                # so the message history stays consistent (every tool_call must have a response).
                remaining = tool_calls[i + 1:]
                if remaining:
                    log.warning("done() called mid-batch with %d unexecuted tool call(s) — adding placeholders", len(remaining))
                for rtc in remaining:
                    rname = (rtc.get("function") or {}).get("name") or "unknown_tool"
                    messages.append({"role": "tool", "tool_call_id": rtc.get("id", ""),
                                     "name": rname, "content": "Skipped — done() called in same batch."})
                if summary:
                    messages.append({"role": "assistant", "content": summary})
                messages.append({"role": "system", "content": f"__ingested__:{ingested_flag}"})
                return messages

            if not isinstance(result, str):
                result = json.dumps(result)
            # Gemini requires a non-empty name on every tool response
            if not fn_name:
                fn_name = "unknown_tool"
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                             "name": fn_name, "content": result})

    # Agent exited without calling done() — run post-processing so index stays current.
    ctx = _ctx()
    if ctx._current_source_page or ctx._session_entity_pages or ctx._session_updated_pages:
        log.warning("run_agent_turn: agent never called done() — auto-running post-process")
        _post_process_session()
        _auto_write_log_entry()
    else:
        _rebuild_index({})
    return messages


def stream_agent_turn(client: dict, model: str, messages: list, system: str,
                      stop_event=None) -> Generator:
    """
    Run one user turn and yield newline-delimited JSON events:
      {"type": "tool",      "name": "...", "arg": "..."}
      {"type": "text",      "content": "..."}
      {"type": "retrying",  "attempt": N, "delay": S, "max": M, ["msg": "..."]}
      {"type": "error",     "content": "..."}
      {"type": "done"}
    Phase 1: exponential backoff (max_retries attempts).
    Phase 2: poll every retry_poll_interval seconds indefinitely.
    Updates messages in-place so history can be saved after the generator finishes.
    """
    provider_name  = cfg_active_provider()
    resolved_model = model or cfg_provider(provider_name).get("model") or PROVIDERS.get(provider_name, PROVIDERS["openai"])["default_model"]
    last_user = next(
        (m["content"] for m in reversed(messages)
         if m.get("role") == "user" and isinstance(m.get("content"), str)),
        "",
    )
    log.info("stream_agent_turn: model=%s messages=%d request=%s",
             resolved_model, len(messages), last_user[:120].replace("\n", " "))
    # Label this turn's writes for the page history. An ingest overwrites this the moment
    # read_file touches the raw file (init_session sets "ingest" there), so a request that
    # turns out to be an ingest is labelled as one; anything else stays "chat".
    if not get_write_reason():
        set_write_reason("chat")
    payload_base = {
        "model":      resolved_model,
        "tools":      TOOL_DEFS,
        "max_tokens": cfg_int("llm", "max_tokens", default=16384),
    }

    _round = 0
    _continuations = 0
    _had_tool_calls = False
    _tools_since_last_continuation = 0  # reset each continuation; 0 = no progress = give up
    while True:
        if stop_event and stop_event.is_set():
            log.info("stream_agent_turn: cancelled by stop_event before round %d", _round + 1)
            yield json.dumps({"type": "cancelled"}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
            return
        _round += 1
        payload = dict(payload_base)
        payload["messages"] = [{"role": "system", "content": system}] + messages
        log.debug("Agent round %d: sending %d messages to LLM", _round, len(payload["messages"]))

        max_r = _max_retries()
        poll  = _retry_poll_interval()
        resp  = None
        last_exc = None  # carried into phase 2 to pick its delay; updated every attempt

        # Phase 1: exponential backoff
        for attempt in range(max_r + 1):
            yield from _rpm_wait_streaming()
            try:
                resp, _served_by = _post_with_fallback(client, payload, resolved_model)
                _record_request()
                _inter_delay = cfg_int("llm", "inter_request_delay", 0)
                if _inter_delay > 0:
                    time.sleep(_inter_delay)
                break
            except Exception as e:
                if not _is_retryable(e):
                    log.error("LLM non-retryable error: %s", e)
                    yield json.dumps({"type": "error", "content": _error_message(e)}) + "\n"
                    yield json.dumps({"type": "done"}) + "\n"
                    return
                last_exc = e
                if attempt == max_r:
                    break  # exhausted phase 1 — fall through to phase 2
                delay = _retry_delay(attempt + 1, e)
                log.warning("LLM retryable error (attempt %d/%d, delay %ds): %s",
                            attempt + 1, max_r, delay, e)
                yield json.dumps(_retry_event(attempt + 1, delay, max_r, e)) + "\n"
                time.sleep(delay)

        # Phase 2: poll indefinitely until provider recovers. A daily-quota error uses the
        # coarser long-backoff interval instead of retry_poll_interval — see
        # _daily_quota_poll_interval. Re-evaluated every iteration from the most recently
        # caught exception, so it reverts to normal pacing if a later attempt hits a
        # different, non-daily-quota error.
        if resp is None:
            poll_attempt = 0
            while True:
                poll_attempt += 1
                delay = (_daily_quota_poll_interval()
                         if isinstance(last_exc, _LLMError) and last_exc.long_backoff else poll)
                log.warning("LLM unavailable — polling indefinitely (attempt %d, delay %ds)",
                            poll_attempt, delay)
                yield json.dumps({
                    "type":    "retrying",
                    "attempt": poll_attempt,
                    "delay":   delay,
                    "max":     None,
                    "msg":     f"Provider unavailable — retrying in {delay}s (attempt {poll_attempt})",
                }) + "\n"
                time.sleep(delay)
                yield from _rpm_wait_streaming()
                try:
                    resp, _served_by = _post_with_fallback(client, payload, resolved_model)
                    _record_request()
                    break
                except Exception as e:
                    if not _is_retryable(e):
                        log.error("LLM non-retryable error during polling: %s", e)
                        yield json.dumps({"type": "error", "content": _error_message(e)}) + "\n"
                        yield json.dumps({"type": "done"}) + "\n"
                        return
                    last_exc = e

        try:
            msg = resp["choices"][0]["message"]
            # finish_reason "length" means the model hit max_tokens mid-response. On a
            # whole-file update_file that usually truncates the tool-call JSON into a
            # parse error with no obvious cause, so name the real reason in the log.
            if (resp["choices"][0].get("finish_reason") or "") == "length":
                log.warning("LLM response hit max_tokens (finish_reason=length) — output was "
                            "cut off. If this is an update_file on a large page, the page has "
                            "outgrown a single-response rewrite.")
        except (KeyError, IndexError) as e:
            log.error("Malformed LLM response: %s  raw=%s", e, str(resp)[:500])
            yield json.dumps({"type": "error",
                              "content": f"Malformed response from LLM: {e}"}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
            return

        content    = msg.get("content") or ""
        tool_calls = msg.get("tool_calls") or []

        if not content and not tool_calls:
            if _had_tool_calls and _tools_since_last_continuation > 0:
                _continuations += 1
                _tools_since_last_continuation = 0
                log.warning("LLM empty response mid-task (round %d) — compressing history and continuing (continuation %d)",
                            _round, _continuations)
                yield json.dumps({"type": "tool", "name": "↻ continuing…", "arg": ""}) + "\n"

                # Compress history: strip bulky tool responses and write arguments,
                # replacing them with a compact done-so-far summary. This prevents
                # the context window from filling with echoed file contents.
                written, read_files, called = [], [], []
                for m in messages:
                    if m.get("role") == "assistant" and m.get("tool_calls"):
                        for tc in m["tool_calls"]:
                            fn  = (tc.get("function") or {}).get("name", "")
                            try:
                                args = parse_tool_args(tc)
                            except Exception:
                                args = {}
                            path = args.get("path", "")
                            if fn == "update_file" and path:
                                written.append(path)
                            elif fn == "read_file" and path:
                                read_files.append(path)
                            elif fn and fn not in ("done",):
                                called.append(fn + (f"({path})" if path else ""))

                # Rebuild messages: keep only non-tool-call turns + original user message
                messages[:] = [m for m in messages
                               if m.get("role") == "user"
                               or (m.get("role") == "assistant"
                                   and not m.get("tool_calls")
                                   and m.get("content"))]

                parts = ["You were mid-task and hit a context limit. Here is what you have already done:"]
                if written:
                    parts.append("Files written: " + ", ".join(written))
                if read_files:
                    parts.append("Files read: " + ", ".join(read_files))
                if called:
                    parts.append("Other tools called: " + ", ".join(called))
                parts.append("\nContinue from the next incomplete step. Do NOT re-read or re-write files "
                             "already listed above. Call done() when all steps are finished.")
                messages.append({"role": "user", "content": "\n".join(parts)})
                log.info("Compressed to %d messages for continuation", len(messages))
                continue

            if _continuations > 0:
                # A continuation round produced nothing — model has no more work to do
                # but failed to call done(). The actual wiki content is already on disk.
                # Auto-complete rather than surfacing a confusing error.
                log.warning("LLM returned empty in continuation round %d — auto-completing "
                            "(%d continuations, work on disk)", _round, _continuations)
                yield json.dumps({"type": "done"}) + "\n"
                return
            log.error("LLM returned empty response (round %d, model=%s) — no tool calls made",
                      _round, resolved_model)
            yield json.dumps({"type": "error",
                              "content": "The model returned an empty response without calling done(). "
                                         "Try again or switch to a more capable model."}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
            return

        stored: dict = {"role": "assistant"}
        if tool_calls:
            # Pass through raw tool_calls unchanged — Gemini thinking mode attaches
            # a thought_signature to each call that must be echoed back verbatim.
            # Do NOT store content alongside tool_calls: Gemini's OpenAI-compatible
            # layer may split a message with both into two separate model turns,
            # violating ordering rules and causing 400 errors on subsequent calls.
            stored["tool_calls"] = tool_calls
        else:
            stored["content"] = content
        messages.append(stored)

        if content:
            log.debug("LLM text: %s", content[:120].replace("\n", " "))
            yield json.dumps({"type": "text", "content": content}) + "\n"

        if not tool_calls:
            break

        _had_tool_calls = True
        _tools_since_last_continuation += len(tool_calls)
        for i, tc in enumerate(tool_calls):
            fn_name = (tc.get("function") or {}).get("name") or ""
            # Strip hallucinated "api:" prefix (Gemini OpenAI-compat quirk)
            if fn_name not in TOOL_FNS and fn_name.startswith("api:"):
                fn_name = fn_name[4:]
            # Tolerate LLM hallucinating scope tokens in the tool name
            # e.g. "search_wiki in:sources" → tool=search_wiki, query prepended with "in:sources"
            _scope_in_name = ""
            if fn_name not in TOOL_FNS and " " in fn_name:
                _base, _rest = fn_name.split(" ", 1)
                if _base in TOOL_FNS:
                    fn_name = _base
                    _scope_in_name = _rest
            fn = TOOL_FNS.get(fn_name)
            try:
                args        = parse_tool_args(tc)
                if _scope_in_name and "query" in args:
                    args["query"] = args["query"] + " " + _scope_in_name
                elif _scope_in_name:
                    args["query"] = _scope_in_name
                arg_preview = tool_arg_preview(fn_name, args)
                # Logged BEFORE the call, not after. It used to be after, so a tool that
                # blocked wrote nothing at all — an ingest wedged mid-round and the last
                # line in the log was the LLM response, with no way to tell which tool it
                # had gone into. A line here costs nothing and names the culprit.
                log.debug("Tool call: %s  arg=%s", fn_name or "(unknown)", arg_preview[:60])
                result  = _call_tool(fn_name, fn, args)
            except json.JSONDecodeError as e:
                log.error("Tool %s: failed to parse arguments JSON: %s", fn_name, e)
                arg_preview = ""
                result      = f"Error: malformed tool arguments: {e}"
            except Exception as e:
                # A malformed tool call must not unwind the agent loop and lose the whole
                # ingest — post_process, the log entry and the index rebuild all happen at
                # the end. Report it back so the LLM can correct and continue.
                log.error("Tool %s raised %s: %s", fn_name or "(unknown)",
                          type(e).__name__, e, exc_info=True)
                arg_preview = ""
                result      = f"Error: {type(e).__name__}: {e}"

            result_preview = str(result)[:200].replace("\n", " ") if isinstance(result, str) else str(result)[:200]
            log.debug("Tool result [%s]: %s", fn_name or "(unknown)", result_preview)
            if fn_name in _PAGE_WRITE_TOOLS and not result_preview.lower().startswith("error"):
                _prog = _ingest_progress()
                if _prog:
                    log.info("%s", _prog)
            # Computed once, here, because the progress views need it too: a tool line
            # is emitted whether the call succeeded or was REFUSED, and without this the
            # two are indistinguishable. Observed: create_file for an entity page before
            # the source page existed was refused, the line appeared anyway, and once the
            # path became a link that line asserted a page that was never written.
            ok = not (isinstance(result, str) and result.lower().startswith("error"))
            # Record for log entry — skip done() itself
            if fn_name != "done":
                _ctx()._session_tool_calls.append((fn_name, arg_preview, ok,
                                                   _failure_reason(result, ok)))

            # done() is a control signal — it ends the loop, not a message for the LLM.
            if isinstance(result, str) and result.startswith(_DONE_SENTINEL):
                payload = result[len(_DONE_SENTINEL):]
                ingested_flag, _, summary = payload.partition("|")
                log.info("Agent called done() in round %d (ingested=%s): %s", _round, ingested_flag, summary[:120])
                _post_process_session()
                _auto_write_log_entry()
                # Append placeholder responses for any unexecuted tool calls in this batch.
                remaining = tool_calls[i + 1:]
                if remaining:
                    log.warning("done() called mid-batch with %d unexecuted tool call(s) — adding placeholders", len(remaining))
                for rtc in remaining:
                    rname = (rtc.get("function") or {}).get("name") or "unknown_tool"
                    messages.append({"role": "tool", "tool_call_id": rtc.get("id", ""),
                                     "name": rname, "content": "Skipped — done() called in same batch."})
                if summary:
                    yield json.dumps({"type": "text", "content": _linkify_summary(summary)}) + "\n"
                else:
                    yield json.dumps({"type": "text", "content": "Done."}) + "\n"
                # Stamp ingested flag into messages so on_done() callbacks can check it.
                messages.append({"role": "system", "content": f"__ingested__:{ingested_flag}"})
                yield json.dumps({"type": "done", "ingested": ingested_flag == "1"}) + "\n"
                return

            yield json.dumps({"type": "tool", "name": fn_name or "(unknown)",
                              "arg": arg_preview, "ok": ok,
                              "why": _failure_reason(result, ok)}) + "\n"
            if not isinstance(result, str):
                result = json.dumps(result)
            # Gemini requires a non-empty name on every tool response
            if not fn_name:
                fn_name = "unknown_tool"
            messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                             "name": fn_name, "content": result})

        if stop_event and stop_event.is_set():
            log.info("stream_agent_turn: cancelled by stop_event after tool calls in round %d", _round)
            yield json.dumps({"type": "cancelled"}) + "\n"
            yield json.dumps({"type": "done"}) + "\n"
            return

    # Agent exited the loop via a text reply instead of calling done().
    # Run post-processing and write the log entry so work isn't silently lost.
    ctx = _ctx()
    if ctx._current_source_page or ctx._session_entity_pages or ctx._session_updated_pages:
        log.warning("stream_agent_turn: agent never called done() — auto-running post-process")
        _post_process_session()
        _auto_write_log_entry()
        messages.append({"role": "system", "content": "__ingested__:1"})
        yield json.dumps({"type": "done", "ingested": True}) + "\n"
    else:
        _rebuild_index({})
        yield json.dumps({"type": "done"}) + "\n"
