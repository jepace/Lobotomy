#!/usr/bin/env python3
"""
Lobotomy — Web server

Mobile-friendly web app: chat with AI, browse wiki, capture articles.

Requirements:
  pip install flask markdown
  -- or on FreeBSD --
  pkg install py311-flask py311-markdown

Configuration: copy config.json.example to config.json and edit it.

Usage:
  python3 tools/serve.py
"""

import datetime
import difflib
import functools
import hmac
import ipaddress
import json
import logging
import logging.handlers
import os
import types
import re
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path, PurePosixPath

# ---------------------------------------------------------------------------
# Dependency checks
# ---------------------------------------------------------------------------

missing = []
try:
    from flask import (Flask, Response, abort, flash, g, redirect,
                       render_template, request, session,
                       stream_with_context, url_for, send_file, make_response)
except ImportError:
    missing.append("flask")

try:
    import markdown as md_lib
except ImportError:
    missing.append("markdown")

if missing:
    print(f"Error: missing packages: {', '.join(missing)}")
    print(f"  pip install {' '.join(missing)}")
    sys.exit(1)

sys.path.insert(0, str(Path(__file__).parent))

# ---------------------------------------------------------------------------
# Logging — must be set up before importing agent/job_queue so their loggers
# inherit this configuration.
# ---------------------------------------------------------------------------

def _setup_logging() -> None:
    # Defaults to server.log next to the repo — fine for local/dev use, where you own
    # every file involved. Under the FreeBSD rc.d service (contrib/freebsd/rc.d/lobotomy),
    # the repo tree is root-owned (deploy.sh rsyncs as root) but the process runs as
    # www — it can append to an already-open file, but RotatingFileHandler's rollover
    # needs write+execute on the *directory* to rename into it, which www does not have
    # there. That failed silently-but-loudly forever once the file hit its size cap: every
    # subsequent log call retried the rotation, failed, and dumped a full traceback to
    # stderr (which daemon(8) redirects into lobotomy_logfile) — flooding that file far
    # faster than actual app activity. The rc.d script sets LOBOTOMY_LOG_FILE to a
    # dedicated, precmd-owned directory to avoid this; local/dev runs are unaffected.
    _log_file = Path(os.environ.get("LOBOTOMY_LOG_FILE")
                      or (Path(__file__).resolve().parent.parent / "server.log"))
    fmt = logging.Formatter(
        "%(asctime)s  %(name)-22s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    class _MarkedRotatingFileHandler(logging.handlers.RotatingFileHandler):
        """RotatingFileHandler that says goodbye before it rolls over.

        Rotation is otherwise completely silent from the outside: the file someone is
        tailing simply stops, and `tail -f` keeps following the old inode after the
        rename, so it never resumes. That reads exactly like a hung server — it was read
        that way, and cost an afternoon of chasing a job that was in fact running fine.
        One line in the outgoing file says where the rest went.
        """
        def doRollover(self):
            try:
                if self.stream:
                    self.stream.write(
                        f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  lobotomy.log"
                        f"            INFO      --- size cap reached: this file is now "
                        f"{Path(self.baseFilename).name}.1, logging continues in "
                        f"{Path(self.baseFilename).name} (use `tail -F`, not `tail -f`) ---\n")
                    self.stream.flush()
            except (OSError, ValueError):
                pass
            super().doRollover()

    # 2 MB x 3 was too small to be useful here. A single relink sweep logs one autolink
    # line per page — ~7,400 lines, about 1 MB — so a handful of maintenance runs evicted
    # every retained log, which is precisely when the history is wanted. 10 MB x 5 is
    # still only 50 MB on disk.
    fh = _MarkedRotatingFileHandler(
        _log_file, maxBytes=10_000_000, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root = logging.getLogger("lobotomy")
    root.setLevel(logging.DEBUG)
    root.addHandler(fh)
    root.addHandler(sh)

    # Werkzeug's access log goes to the SAME file. It is its own logger, so it was landing
    # on stderr and never in the log anyone reads — and it is the one line that proves a
    # request reached the application at all.
    #
    # That mattered more than it sounds. A user hit a failing save, the on-screen message
    # told them the server log had a traceback, and the log was empty. Two very different
    # situations produce an empty log: the request never arrived (a proxy answered), or it
    # arrived and nothing logged it. Without the access line those are indistinguishable,
    # so "the log shows nothing" could not be used as evidence either way. With it, silence
    # means the request never got here — which points at the proxy rather than at Flask.
    wz = logging.getLogger("werkzeug")
    wz.setLevel(logging.INFO)
    wz.addHandler(fh)
    wz.propagate = False      # it already reaches stderr through its own default handler

_setup_logging()
log = logging.getLogger("lobotomy.serve")


def _install_stack_dumper() -> None:
    """kill -USR1 <pid> writes every thread's stack next to the log.

    A job that stops making progress leaves nothing to go on: the worker is one thread of
    a long-lived process, and whatever it is blocked in is by definition not logging. The
    only question worth asking then is "where is it", and this answers it without killing
    the process and losing the run. Writes to a file rather than stderr because a service
    manager may not be capturing stderr anywhere findable.
    """
    import faulthandler
    try:
        import signal
        dest = Path(os.environ.get("LOBOTOMY_LOG_FILE")
                    or (Path(__file__).resolve().parent.parent / "server.log"))
        _stack_file = dest.with_name("server-stacks.log")
        _fh = open(_stack_file, "a", buffering=1)          # kept open: the handler cannot
        faulthandler.register(signal.SIGUSR1, file=_fh,     # safely open one when it fires
                              all_threads=True, chain=False)
        log.info("stack dumper armed — kill -USR1 %d writes all thread stacks to %s",
                 os.getpid(), _stack_file)
    except (AttributeError, ValueError, OSError) as e:      # no SIGUSR1 on this platform
        log.debug("stack dumper unavailable: %s", e)


_install_stack_dumper()

# Suppress noisy polling endpoints from werkzeug's access log.
class _SuppressPollingPaths(logging.Filter):
    _QUIET = {"/chat/status", "/api/status", "/inbox/list", "/chat/events"}
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(p in msg for p in self._QUIET)

logging.getLogger("werkzeug").addFilter(_SuppressPollingPaths())

from config import (cfg_get, cfg_bool, cfg_int, validate_config,
                    cfg_active_provider, cfg_provider, cfg_available_models,
                    cfg_all_providers, cfg_write_llm)
from agent import (
    deferred_autolink,
    lookup_text,
    _spawn_autolink, REPO_ROOT, WIKI_DIR, RAW_DIR, page_display_title, _H1_RE,
                   tool_arg_preview, parse_tool_args, _decode_stray_escapes,
                   fm_scalar, fm_quote, parse_tags_line, first_desc_line,
                   _page_section_names,
                   write_reason, page_history,
                   get_client_and_model, orientation_message,
                   stream_agent_turn, run_agent_turn, system_prompt,
                   _fix_wiki_links, _rebuild_index, _validate_ingest,
                   heal_index_if_stale, heal_pages, _atomic_write, search_wiki_core,
                   HISTORY_DIR, wiki_pages, _autolink, relink_all, begin_write_scope,
                   session_touched_pages as agent_session_touched_pages,
                   _normalize_capture_url,
                   _read_file, _read_section, init_session,
                   output_budget, output_budget_tokens,
                   immutable_page_reason, _replace_text, _unlinked_len,
                   duplicate_page_groups, DUPLICATE_MATCH_KINDS,
                   # For /api/mcp/curate/create. Imported by NAME rather than reached as
                   # `agent.x`: serve.py has no module-level `import agent`, so that is a
                   # NameError at runtime, and this file has already shipped one of those
                   # inside a try/except that swallowed it. Binding the value is safe for
                   # these three — a compiled regex and two constant tables, none of them
                   # a path the test harness rebinds.
                   ensure_h1, _SLUG_RE, _RENAME_DIR_TYPE, which_source, cite_sources,
                   set_utility_tag, _TODO_TAG,
                   set_page_fields, SETTABLE_PAGE_FIELDS,
                   rename_page as agent_rename_page,
                   merge_page as agent_merge_page)

from job_queue import JobQueue
from auth  import (user_exists, create_user, authenticate, get_user, update_password,
                   set_verified, create_token, consume_token, record_attempt,
                   is_locked_out, send_verification_email, send_reset_email,
                   maybe_send_verification, _resend_ready,
                   get_settings, update_settings)

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = Flask(__name__, template_folder="templates")

_secret_file = WIKI_DIR / ".secret"
_secret = cfg_get("server", "secret")
if _secret:
    app.secret_key = _secret
elif _secret_file.exists():
    app.secret_key = _secret_file.read_text().strip()
else:
    _key = os.urandom(24).hex()
    _secret_file.write_text(_key)
    app.secret_key = _key

app.config.update(
    SESSION_COOKIE_HTTPONLY = True,
    SESSION_COOKIE_SAMESITE = "Lax",
    SESSION_COOKIE_SECURE   = cfg_bool("server", "https"),
)

@app.after_request
def add_cors_headers(response):
    """Add CORS headers for cross-origin requests."""
    if request.path.startswith("/api/"):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Max-Age"] = "3600"
    return response

@app.before_request
def handle_preflight():
    """Handle CORS preflight requests."""
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        response = make_response("", 204)
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Max-Age"] = "3600"
        return response

# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _wants_json() -> bool:
    """True when this request came from fetch() and expects a JSON reply.

    A logged-out POST used to be answered with a 302 to the login page, and `fetch` follows
    a redirect transparently — so the browser received the login page's HTML with status
    200, and `await resp.json()` died on the `<` of `<!DOCTYPE`. What the user saw was
    "Save failed: JSON.parse: unexpected character at line 1 column 1", which names neither
    the cause (the session had expired) nor the move (log in again), and the article they
    had just pasted was still unsaved in the textarea.

    Three independent signals, because a request need only match one: an explicit JSON body
    (every POST here sends one), an Accept header preferring JSON over HTML, and the
    fetch-marker header the helper in base.html sets. A browser NAVIGATION matches none of
    them and still gets the redirect, which is what makes the login flow work.
    """
    if request.headers.get("X-Requested-With") == "fetch":
        return True
    if request.is_json:
        return True
    acc = request.accept_mimetypes
    return bool(acc["application/json"] and acc["application/json"] >= acc["text/html"])


def _auth_required_response(setup: bool = False):
    """401 for a fetch, a redirect for a navigation. Principle 4: name the move."""
    if _wants_json():
        where = url_for("setup") if setup else url_for("auth_login")
        return {"error": ("This server needs setting up first." if setup else
                          "Your session has expired — sign in again to continue."),
                "login_required": True, "login_url": where}, 401
    if setup:
        return redirect(url_for("setup"))
    next_url = request.full_path.rstrip("?")
    return redirect(url_for("auth_login", next=next_url))


_SLOW_REQUEST_MS = 2000
# Polled every 8s by an open inbox tab, so logging them buries everything else.
_QUIET_PATHS = ("/inbox/list", "/chat/status", "/chat/queue", "/static/")


_LOW_DISK_BYTES = 500 * 1024 * 1024      # 500MB


def _tune_gil() -> float:
    """Hand the interpreter over more often, so a page view is not stuck behind an ingest.

    Reported as *"navigating while it is ingesting an article has gotten painful"*, then
    *"clicking Read page is taking like 18 seconds"* — and the log, once slow GETs were
    logged at all, showed the mechanism exactly:

        15:49:52  Tool call: update_section … barack-obama.md § Overview
        15:50:08  (the page request arrives)
        15:50:31  autolink: linked 62 title(s) (39.1s, 16702 titles checked)
        15:50:32  GET /wiki/sources/… -> 200 in 23491ms  << SLOW

    The request arrived 16s into a 39-second autolink and finished ONE SECOND after it
    ended. Not slowed in proportion — held, then released.

    **It is not one long hold.** A monitor thread through a 53-second autolink at 16,700
    titles saw a MAX stall of 19ms and zero stalls over 100ms, so no single call hogs the
    interpreter. What it saw is the median: a thread asking for 1ms waited **6.35ms** to
    be given the interpreter back, every time. A request needing a few hundred of those
    round trips pays seconds for a page that renders in 21ms alone, and no amount of
    trimming its syscalls changes the multiplier — measured at **133×**, and cutting
    `wiki_sections`' full directory glob moved it only 3213ms → 2786ms.

    `sys.setswitchinterval` is that round trip. Measured, same page, same autolink:

        5ms   (the default)   2496ms
        1ms                    558ms
        0.2ms                  157ms      <- 16x

    **And it costs the ingest nothing**: the same autolink ran 56.5s / 36.7s / 38.5s at
    those three settings, so the work does not get slower — only more interruptible. That
    is the whole trade, and it is why this is worth a line of code rather than a second
    process. A split is still the robust answer for CPU this heavy; this is what makes
    the machine usable before then, and it does not make the split harder.
    """
    iv = cfg_get("server", "gil_switch_interval", 0.0002)
    try:
        iv = float(iv)
    except (TypeError, ValueError):
        log.warning("server.gil_switch_interval is not a number (%r) — leaving default", iv)
        return sys.getswitchinterval()
    # A nonsensical value is worse than the default: 0 spins, and something large makes
    # exactly the stall this exists to remove. Clamp rather than refuse, and say so.
    if not (0.00001 <= iv <= 0.05):
        log.warning("server.gil_switch_interval %.6fs out of range — leaving default", iv)
        return sys.getswitchinterval()
    sys.setswitchinterval(iv)
    log.info("GIL switch interval set to %.1fms (was %.1fms) — keeps page views "
             "responsive while an ingest is linking",
             iv * 1000, 5.0)
    return iv


def _warn_low_disk(path=None) -> int:
    """Log how much room is left, loudly when it is nearly gone. Returns bytes free.

    A full filesystem does not look like a full filesystem from in here. nginx spools a
    request body larger than `client_body_buffer_size` to disk, so when `/var` filled, the
    symptom was that LONG pastes failed and short ones did not — for days, with nothing in
    this log, because nginx never forwarded them. The actual error was one line in nginx's
    log: `pwritev() ... failed (28: No space left on device)`.

    Writing the number at startup would not have prevented it, but it would have been the
    first thing anyone read. It is also what the history store needs: `_snapshot_version`
    keeps 50 revisions PER PAGE with no aggregate cap, so at ~11,000 pages the store grows
    without anything ever reporting its size (`tools/prune_history.py` now does).
    """
    try:
        free = shutil.disk_usage(path or WIKI_DIR).free
    except OSError as e:
        log.warning("could not check free disk space: %s", e)
        return -1
    gb = free / (1024 ** 3)
    if free < _LOW_DISK_BYTES:
        log.warning("LOW DISK: only %.2fGB free. Saving a long article needs room for the "
                    "proxy to spool the request body — at this level it fails with "
                    "'No space left on device' and nothing reaches this log. "
                    "python3 tools/prune_history.py shows what the history store costs.",
                    gb)
    else:
        log.info("disk: %.1fGB free", gb)
    return free


# ---------------------------------------------------------------------------
# Who is actually talking to us, and keeping a port scan out of the one log
# this project reads.
# ---------------------------------------------------------------------------

def _client_ip() -> str:
    """The address that actually made the request, not the proxy's.

    Everything arrives through nginx, so `request.remote_addr` is the PROXY on every
    single line — the same 192.168.x.x for a scan and for the owner loading
    /reading-list. Asked "am I being probed, are we cool?", the application log could not
    say where any of it came from; only nginx's log could.

    **X-Forwarded-For is attacker-controlled**, so it is trusted only when the immediate
    peer is private or loopback — i.e. our own proxy. Reached directly, this returns the
    real peer rather than believing a header anyone can send. The RIGHTMOST entry is the
    one our proxy observed; anything to the left of it was supplied by the client and is
    not evidence of anything.
    """
    peer = (request.remote_addr or "").strip()
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return peer or "?"
    if not (addr.is_private or addr.is_loopback):
        return peer
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[-1].strip() or peer


# A scan is 30+ requests in 15 seconds, each for a path that matches no route. Logged one
# line apiece they bury an ingest in progress — and this project has already had its disk
# filled once by its own log volume, so "every probe gets a line" is not a safe default.
# They are not dropped either: silence would make the next question unanswerable. The
# first is logged, the rest are counted, and a summary lands per window.
_PROBE_WINDOW_S = 30.0
_PROBE_BURST = 25
_probe_lock = threading.Lock()
_probe_state = {}          # ip -> [count_since_summary, window_started, latest_path]


def _note_probe(ip: str, path: str) -> "str | None":
    """Record one unmatched-route request. Returns a line to log, or None to stay quiet."""
    now = time.monotonic()
    with _probe_lock:
        st = _probe_state.get(ip)
        if st is None or now - st[1] > _PROBE_WINDOW_S:
            _probe_state[ip] = [0, now, path]
            return (f"probe: {path} from {ip} matched no route — scanning for someone "
                    f"else's backdoor. Further probes from this address are summarized.")
        st[0] += 1
        st[2] = path
        if st[0] >= _PROBE_BURST:
            n, started = st[0], st[1]
            _probe_state[ip] = [0, now, path]
            return (f"probe: {n} more unmatched paths from {ip} in {now - started:.0f}s "
                    f"(latest {path})")
    return None


@app.after_request
def _log_request(resp):
    """One line per state-changing request: method, path, status, milliseconds.

    Added because a failed save could not be diagnosed from the log at all. The browser
    said "JSON.parse: unexpected character at line 1 column 1", which only means the reply
    was not JSON, and the server said nothing whatsoever — so there was no way to tell
    these three apart:

      * the request never reached Flask (a proxy answered: 413, 502, 504, all HTML);
      * it reached Flask and crashed (now also logged with a traceback by _unhandled);
      * it reached Flask, succeeded, and something downstream mangled or truncated it.

    They need opposite fixes, and guessing between them cost several rounds. A 200 in this
    log against a parse error in the browser means the fault is downstream; no line at all
    means the request never arrived. The duration is here because a proxy read timeout is
    the likeliest downstream cause and it shows up as a request that ran long.
    """
    try:
        # A 404 where NO route matched is a scanner asking for /admin.php, not a user
        # reaching a page that is gone. Flask tells them apart: url_rule is None only when
        # nothing matched at all. The second kind still gets its own line.
        if resp.status_code == 404 and request.url_rule is None:
            line = _note_probe(_client_ip(), request.path)
            if line:
                log.warning("%s", line)
        else:
            ms = (time.monotonic() - g.get("_t0", time.monotonic())) * 1000
            # A SLOW GET is logged even though an ordinary one is not. Reported as
            # *"clicking Read page after successful ingestion is taking like 18
            # seconds"* — and there was no line for it anywhere, because the condition
            # here was `method != "GET" or status >= 400`, so a successful GET was
            # invisible at any duration. `_SLOW_REQUEST_MS` existed and only ever chose
            # the LEVEL for requests already being logged; it never admitted one.
            #
            # That is this project's own "silence is not evidence" rule turned against
            # it: an empty log was being read as "the request never arrived" when it
            # could equally mean "it arrived and took 18 seconds". A slow page view is
            # the single most useful line the server can write about itself, and it was
            # the one shape it could not write. Volume is not a concern — this fires
            # only above the threshold, where the request has already cost 2s.
            _slow = ms > _SLOW_REQUEST_MS
            if (_slow or request.method != "GET" or resp.status_code >= 400) \
                    and not request.path.startswith(_QUIET_PATHS):
                log.log(logging.WARNING if (resp.status_code >= 400 or _slow)
                        else logging.INFO,
                        "%s %s -> %d in %dms from %s%s", request.method, request.path,
                        resp.status_code, ms, _client_ip(),
                        "  << SLOW" if _slow else "")
    except Exception:           # logging must never break the response it describes
        pass
    return resp


@app.before_request
def _mark_request_start():
    g._t0 = time.monotonic()


@app.errorhandler(Exception)
def _unhandled(e):
    """A crash answers a fetch in JSON, and always lands in OUR log.

    Flask's default is an HTML 500 page, which `fetch` hands to `resp.json()` — the same
    shape as the expired-session bug, and the client can only guess at the cause. Observed
    once that guess was in place: a real HTTP 500 from /inbox/edit was reported to the user
    as "you may have been signed out", a move that could not fix it.

    It also logs to `lobotomy.serve` rather than only to Flask's own `app.logger`, so the
    traceback is in the same file as everything else when someone goes looking.
    """
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e                                   # 404s and friends are not crashes
    log.exception("unhandled error serving %s %s", request.method, request.path)
    if _wants_json():
        return {"error": (f"The server hit an error handling this request "
                          f"({type(e).__name__}). It is a fault on the server — the "
                          f"traceback is in the server log."),
                "detail": str(e)[:300]}, 500
    raise e


def require_login(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not user_exists():
            return _auth_required_response(setup=True)
        if not session.get("logged_in"):
            return _auth_required_response()
        return f(*args, **kwargs)
    return decorated


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if user_exists():
        return redirect(url_for("auth_login"))
    error = None
    email = ""
    if request.method == "POST":
        email    = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        confirm  = request.form.get("confirm", "")
        if not email or not password:
            error = "Email and password are required."
        elif password != confirm:
            error = "Passwords do not match."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        else:
            try:
                create_user(email, password)
                session["logged_in"] = True
                session["email"] = email
                return redirect(url_for("chat"))
            except RuntimeError as e:
                error = str(e)
    return render_template("setup.html", error=error, email=email)


@app.context_processor
def inject_globals():
    path = request.path
    if path.startswith("/wiki"):
        active = "wiki"
    elif path.startswith("/inbox") or path.startswith("/reading-list"):
        active = "inbox"
    elif path.startswith("/settings"):
        active = "settings"
    else:
        active = "chat"
    user = get_user() if session.get("logged_in") else None
    return {"active": active, "current_user": user}

# ---------------------------------------------------------------------------
# Blog helpers
# ---------------------------------------------------------------------------

def _parse_frontmatter(text: str) -> tuple:
    """Return (meta_dict, body_text) from a markdown file with YAML frontmatter."""
    meta = {}
    if not text.startswith("---"):
        return meta, text
    lines = text.split("\n")
    end = -1
    for i, line in enumerate(lines[1:], 1):
        if line.rstrip() == "---":
            end = i
            break
    if end == -1:
        return meta, text
    for line in lines[1:end]:
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1]
            meta[k] = [fm_scalar(x) for x in inner.split(",") if x.strip()]
            continue
        # agent.fm_scalar so this agrees with every reader in agent.py: matched wrapper
        # pairs off, backticks out, and the escaping fm_quote writes undone — otherwise a
        # title containing a quote would render with visible backslashes.
        v = fm_scalar(v)
        if v.lower() == "true":
            meta[k] = True
        elif v.lower() == "false":
            meta[k] = False
        else:
            meta[k] = v
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return meta, body



# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/auth/login", methods=["GET", "POST"])
def auth_login():
    if session.get("logged_in"):
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        email    = (request.form.get("email")    or "").strip()
        password = (request.form.get("password") or "").strip()
        ok, msg  = authenticate(email, password)
        record_attempt(ok)
        if ok:
            session.clear()
            session["logged_in"]  = True
            session.permanent     = True
            app.permanent_session_lifetime = datetime.timedelta(days=30)
            next_url = request.args.get("next") or ""
            # Only follow safe relative paths (no scheme, no host, no path traversal)
            if not next_url.startswith("/") or "//" in next_url or "%2f" in next_url.lower():
                next_url = url_for("index")
            return redirect(next_url)
        error = msg

    return render_template("login.html", error=error)


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return redirect(url_for("auth_login"))


@app.route("/auth/verify/<token>")
def auth_verify(token):
    if consume_token(token, "verify"):
        set_verified()
        return render_template("verify_done.html")
    return render_template("verify_done.html", error="This link is invalid or has expired.")


@app.route("/auth/resend-verification", methods=["POST"])
def auth_resend_verification():
    sent = maybe_send_verification()
    msg  = "Verification email sent." if sent else "Could not send email — check RESEND_API_KEY."
    return render_template("verify_pending.html", message=msg)


@app.route("/auth/forgot", methods=["GET", "POST"])
def auth_forgot():
    message = None
    if request.method == "POST":
        if not _resend_ready():
            message = "Password reset requires Resend. Set RESEND_API_KEY."
        else:
            user = get_user()
            if user:
                token = create_token("reset", hours=1)
                send_reset_email(user["email"], token)
            # Always show the same message to prevent email enumeration
            message = "If that email is registered, a reset link has been sent."
    return render_template("forgot_password.html", message=message)


@app.route("/auth/reset/<token>", methods=["GET", "POST"])
def auth_reset(token):
    error = None
    if request.method == "POST":
        pw1 = request.form.get("password",  "")
        pw2 = request.form.get("password2", "")
        if len(pw1) < 10:
            error = "Password must be at least 10 characters."
        elif pw1 != pw2:
            error = "Passwords do not match."
        else:
            if consume_token(token, "reset"):
                update_password(pw1)
                session.clear()
                return render_template("login.html",
                                       message="Password updated. Please log in.")
            error = "This reset link is invalid or has expired."
    return render_template("reset_password.html", token=token, error=error)

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@app.route("/settings")
@require_login
def settings_page():
    user = get_user() or {}
    settings = get_settings()
    push_key = _api_key("push_key")
    mcp_key  = _api_key("mcp_key")
    # Where a live key came from, so the page can say so. A key shadowing config.json
    # without a word is how someone edits the file and cannot work out why nothing
    # changed — the same class of confusion as a settings click that does not take.
    mcp_key_source = ("settings" if (settings or {}).get("api_mcp_key") is not None
                      else ("config.json" if mcp_key else ""))
    curate_key = _api_key("curate_key")
    lookup_key = _api_key("lookup_key")
    base_url = cfg_get("server", "base_url", "http://localhost:8080").rstrip("/")
    active_provider = cfg_active_provider()
    all_providers   = cfg_all_providers()
    active_model    = cfg_provider(active_provider).get("model", "")
    provider_models = {p: cfg_available_models(p) for p in all_providers}
    return render_template("settings.html",
                           user=user,
                           settings=settings,
                           push_key=push_key,
                           mcp_key=mcp_key,
                           curate_key=curate_key,
                           lookup_key=lookup_key,
                           mcp_key_source=mcp_key_source,
                           mcp_default_budget=mcp_server_default_budget(),
                           base_url=base_url,
                           active_provider=active_provider,
                           all_providers=all_providers,
                           active_model=active_model,
                           provider_models=provider_models)


def mcp_server_default_budget() -> int:
    """`mcp_server.DEFAULT_BUDGET_TOKENS`, so the settings page quotes the real number.

    Imported lazily and with a fallback: the MCP client script is not needed to run the
    server, and a settings page that 500s because an unrelated module moved would be a
    poor trade for one default in a code block.
    """
    try:
        return int(_mcp_module().DEFAULT_BUDGET_TOKENS)
    except Exception:
        # **Not 200,000.** That was this constant's original value and it was a false
        # claim — ~800,000 characters in one response, which no model emits, taught four
        # guards to approve a rewrite that would run out of room. A fallback that quotes
        # the number the real constant no longer holds is the same lie with an extra step.
        return 64_000


def _mcp_module():
    """The MCP protocol module — the tool catalogue and the JSON-RPC dispatch.

    Imported lazily for `mcp_server_default_budget`'s reason: `/mcp` and the settings page
    want it, and nothing else does, so a problem in it should cost those two rather than
    the whole server. The import is cheap and cached by Python after the first call.
    """
    import mcp_server
    return mcp_server


#: Keys the settings page can mint. `push_key` is deliberately NOT here: it rides on a
#: phone and in a bookmark, and rotating it silently breaks the share sheet.
_SETTINGS_KEYS = ("mcp_key", "curate_key", "lookup_key")


@app.route("/settings/mcp-key", methods=["POST"])
@require_login
def settings_mcp_key():
    """Generate, rotate or revoke the MCP API key.

    Asked for as *"Key should be in a file, not environment. User settings page has all
    the mcp stuff settable there?"* — the key half belongs here, because rotating a secret
    is a settings action and the alternative is hand-editing `config.json` on the jail.
    The CLIENT half (which machine runs the server, its base URL, its output budget) is
    not settable from here and cannot be: it lives on whatever machine runs
    `mcp_server.py`. The page gives that half as a file to save instead.

    Generating ALWAYS replaces. There is no "add a second key": one secret with one
    lifecycle is what makes revoke mean something, and a rotate that left the old key
    working would be a revoke that silently did not.
    """
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "generate").strip()
    which = (data.get("key") or "mcp_key").strip()
    if which not in _SETTINGS_KEYS:
        return {"error": f"unknown key {which!r}", "code": "BAD_KEY"}, 400
    if action == "revoke":
        # Stored as an explicit empty string rather than deleted, because deleting it
        # would fall back to config.json — revoking a key and having the old one keep
        # working is the one outcome this must not produce. See `_api_key`.
        update_settings({f"api_{which}": ""})
        log.info("%s revoked from /settings", which)
        return {"ok": True, "revoked": True, "key": "", "which": which}
    if action != "generate":
        return {"error": f"unknown action {action!r}", "code": "BAD_ACTION"}, 400
    key = secrets.token_hex(32)
    update_settings({f"api_{which}": key})
    # The key itself is NEVER logged: this file's own rule for config and auth state, and
    # the log is the one place a secret would outlive its rotation.
    log.info("%s generated from /settings (%d chars)", which, len(key))
    return {"ok": True, "key": key, "source": "settings", "which": which}


@app.route("/settings/password", methods=["POST"])
@require_login
def settings_password():
    data = request.get_json(silent=True) or {}
    current  = data.get("current", "")
    new_pw   = data.get("new", "")
    confirm  = data.get("confirm", "")
    user = get_user()
    if not user:
        return {"error": "Not found"}, 404
    from auth import _verify
    if not _verify(current, user["pw_hash"]):
        return {"error": "Current password is incorrect"}, 400
    if len(new_pw) < 8:
        return {"error": "Password must be at least 8 characters"}, 400
    if new_pw != confirm:
        return {"error": "Passwords do not match"}, 400
    update_password(new_pw)
    return {"ok": True}


@app.route("/settings/preferences", methods=["POST"])
@require_login
def settings_preferences():
    data = request.get_json(silent=True) or {}
    allowed = {"daily_email_enabled", "daily_email_address"}
    patch = {k: v for k, v in data.items() if k in allowed}
    if patch:
        update_settings(patch)
    return {"ok": True}


@app.route("/settings/profile", methods=["POST"])
@require_login
def settings_profile():
    data = request.get_json(silent=True) or {}
    allowed = {"display_name", "timezone"}
    patch = {k: str(v).strip() for k, v in data.items() if k in allowed}
    if patch:
        update_settings(patch)
    return {"ok": True}


@app.route("/api/set-model", methods=["POST"])
@require_login
def api_set_model():
    data = request.get_json(silent=True) or {}
    provider = str(data.get("provider", "")).strip().lower()
    model    = str(data.get("model", "")).strip()
    if not provider:
        return {"error": "provider required"}, 400
    known = cfg_all_providers()
    if provider not in known:
        return {"error": f"Unknown provider '{provider}'"}, 400
    patch: dict = {"active": provider}
    if model:
        patch["providers"] = {provider: {"model": model}}
    try:
        cfg_write_llm(patch)
    except RuntimeError as e:
        return {"error": str(e)}, 500
    return {"ok": True, "provider": provider, "model": model}


# ---------------------------------------------------------------------------
# Chat history
# ---------------------------------------------------------------------------

HISTORY_FILE       = WIKI_DIR / ".chat_history.json"
INBOX_LOG_FILE     = WIKI_DIR / ".inbox_log.json"
DISPLAY_LOG_FILE   = WIKI_DIR / ".chat_display_log.json"
MAX_HISTORY  = 80
MAX_DISPLAY_LOG = 500


def load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            messages = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            messages = _sanitize_history(messages)
            return messages
        except Exception as e:
            log.error("Failed to load/sanitize chat history: %s", e, exc_info=True)
    return []


def _sanitize_history(messages: list) -> list:
    """
    Fix history for Gemini compatibility:
    0. Strip content from assistant messages that also have tool_calls — storing
       both causes Gemini's layer to split them into two model turns, placing a
       function-call turn after a text turn which violates ordering rules.
    1. Backfill 'name' in tool messages from preceding assistant tool_calls.
    2. Remove incomplete tool-call sequences (assistant with tool_calls but
       no following tool responses) — these are left by interrupted ingests
       and cause "function call turn must come after user/function response" errors.
    3. Drop any complete tool-call sequence where responses have unfixable empty names.
    """
    # Pass 0: strip content from tool-call messages to prevent Gemini ordering errors
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls") and "content" in msg:
            del msg["content"]

    # Pass 1: backfill tool response names
    id_to_name = {}
    for msg in messages:
        if msg.get("role") == "assistant":
            for tc in (msg.get("tool_calls") or []):
                tc_id = tc.get("id") or ""
                tc_name = (tc.get("function") or {}).get("name") or ""
                if tc_id and tc_name:
                    id_to_name[tc_id] = tc_name
        elif msg.get("role") == "tool" and not msg.get("name"):
            tc_id = msg.get("tool_call_id") or ""
            if tc_id in id_to_name:
                msg["name"] = id_to_name[tc_id]

    # Pass 2: drop incomplete or broken tool-call blocks
    # An assistant message with tool_calls must be immediately followed by
    # tool response(s) that all have non-empty names.  If the block is absent
    # or any tool response still has an empty name after Pass 1, drop it.
    # Any tool message outside a valid block is orphaned and also dropped.
    clean = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            # Collect the span of tool responses that follow
            j = i + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                j += 1
            if j == i + 1:
                # No tool responses follow — incomplete block, drop it and stop
                break
            # Drop the block if any tool response still has an empty name
            if any(not m.get("name") for m in messages[i + 1 : j]):
                i = j  # skip to after the broken sequence; keep scanning
                continue
            # Valid block — include it
            clean.extend(messages[i:j])
            i = j
        else:
            # Any tool message here is orphaned (not part of a valid assistant
            # tool_call block) — drop it unconditionally to prevent Gemini 400s.
            if msg.get("role") == "tool":
                i += 1
                continue
            clean.append(msg)
            i += 1

    return clean



def _failure_reason_line(result: str) -> str:
    """The first line of a refusal, without the boilerplate — what the saved log shows
    beside a call that did not happen."""
    text = (result or "").split("\n", 1)[0]
    text = re.sub(r"^Error:\s*", "", text)
    text = re.sub(r"^\w+ refused\s*[\u2014-]\s*", "", text)
    return text[:160].strip()


def save_history(messages: list, source: str = "chat") -> None:
    """Append human-readable messages to the display log, then clear AI context."""
    _append_display_log(messages, source)
    clear_history()


def _append_display_log(messages: list, source: str) -> None:
    """Append conversation turns from this job to the persistent display log.

    Each turn is stored as one entry with the user message, the ordered list of
    tool calls made during that turn, and the final assistant reply.
    """
    import re as _re

    def _clean(text: str) -> str:
        text = _re.sub(r'\n*<file path="[^"]*">.*?</file>', "", text, flags=_re.DOTALL)
        text = _re.sub(r'\s*Current wiki state:.*', "", text, flags=_re.DOTALL)
        return text.strip()

    try:
        existing = []
        if DISPLAY_LOG_FILE.exists():
            try:
                existing = json.loads(DISPLAY_LOG_FILE.read_text(encoding="utf-8"))
            except Exception:
                existing = []
        now = datetime.datetime.now().isoformat(timespec="seconds")

        # Walk the message list and group into turns: each user message starts
        # a new turn; tool calls and the final assistant reply belong to it.
        turns = []
        current: dict | None = None
        # A tool line is written whether the call SUCCEEDED or was refused, and the saved
        # log had no way to tell — so a refused create_file redrew as an ordinary line and,
        # once the path became a link, as a link to a page that was never written. The
        # outcome is already in the transcript: each call's result comes back as its own
        # {"role": "tool", "tool_call_id": …} message. Pair them up.
        #
        # Conservative on a missing id: unknown counts as SUCCEEDED, so a provider that
        # omits one gets today's behaviour rather than every line marked as a failure.
        _results = {}
        for m in messages:
            if m.get("role") == "tool" and m.get("tool_call_id"):
                _results[m["tool_call_id"]] = str(m.get("content") or "")
        for m in messages:
            role = m.get("role")
            if role == "user":
                content = m.get("content", "")
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                content = _clean(content)
                if not content:
                    continue
                if current:
                    turns.append(current)
                current = {"role": "user", "content": content, "tools": [], "reply": "", "ts": now, "source": source}
            elif role == "assistant" and current is not None:
                # Collect tool calls from this assistant message.
                for tc in (m.get("tool_calls") or []):
                    fn = (tc.get("function") or {}).get("name", "")
                    try:
                        # The same parse the agent loops use, so a tool call's label here
                        # cannot say something the live stream did not. It also decodes a
                        # double-escaped \uXXXX, which a section name can carry: the live
                        # view would read "§ Trump’s Record" and this one the raw escape.
                        args = parse_tool_args(tc)
                    except Exception:
                        args = {}
                    # The SAME label the live stream shows. This used to take
                    # args["path"] and nothing else, so a turn that read
                    # "update_section …/alberta.md § Overview" while it ran redrew from
                    # history as "update_section …/alberta.md" the moment it finished —
                    # thirty of them against a handful of pages, with no way to tell which
                    # section any had touched.
                    arg = tool_arg_preview(fn, args)
                    if fn and fn not in ("done",):
                        _res = _results.get(tc.get("id") or "", "")
                        _ok = not _res.lower().startswith("error")
                        _mark = "" if _ok else "\u2717 "
                        _why = "" if _ok else "  \u2014 " + _failure_reason_line(_res)
                        current["tools"].append(f"{_mark}{fn}  {arg}".strip() + _why)
                # Capture the final text reply.
                content = m.get("content") or ""
                if isinstance(content, list):
                    content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                content = _clean(content)
                if content:
                    current["reply"] = content
        if current:
            turns.append(current)

        if turns:
            combined = existing + turns
            if len(combined) > MAX_DISPLAY_LOG:
                combined = combined[-MAX_DISPLAY_LOG:]
            DISPLAY_LOG_FILE.write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log.error("Failed to append display log: %s", e)


def load_display_log() -> list:
    import re as _re
    if DISPLAY_LOG_FILE.exists():
        try:
            entries = json.loads(DISPLAY_LOG_FILE.read_text(encoding="utf-8"))
            cleaned = []
            for e in entries:
                c = e.get("content", "")
                c = _re.sub(r'\n*<file path="[^"]*">.*?</file>', "", c, flags=_re.DOTALL).strip()
                c = _re.sub(r'\s*Current wiki state:.*', "", c, flags=_re.DOTALL).strip()
                if c:
                    e = dict(e, content=c)
                    cleaned.append(e)
            return cleaned
        except Exception:
            pass
    return []


def clear_display_log() -> None:
    if DISPLAY_LOG_FILE.exists():
        DISPLAY_LOG_FILE.unlink()


def clear_history() -> None:
    if HISTORY_FILE.exists():
        HISTORY_FILE.unlink()

# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

_MD_EXTENSIONS = ["tables", "toc", "fenced_code", "attr_list", "sane_lists"]

_LIST_ITEM_RE = re.compile(r"^[ \t]*(?:[-*+][ \t]+|\d+[.)][ \t]+)\S")
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)")


def _ensure_blank_line_before_lists(text: str) -> str:
    """Insert a blank line between a paragraph and a list that immediately follows it.

    Both Python-Markdown and CommonMark require this blank line — without it, a `- item`
    line right after a prose line renders as part of that paragraph (literal `-` and all,
    no `<ul>`). The LLM omits it often enough that this is applied as a rendering-time
    backstop rather than relying solely on it writing the blank line itself. Skips fenced
    code blocks so example markdown embedded in a page is never rewritten.
    """
    lines = text.split("\n")
    out = []
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            in_fence = not in_fence
        elif (not in_fence and out and _LIST_ITEM_RE.match(line)
                and out[-1].strip() and not _LIST_ITEM_RE.match(out[-1])):
            out.append("")
        out.append(line)
    return "\n".join(out)


def _rewrite_md_link(href: str, from_page: Path) -> str:
    if href.startswith(("http://", "https://", "/", "#", "mailto:")):
        return href
    resolved = (from_page.parent / href).resolve()
    # Try wiki directory first
    try:
        rel = resolved.relative_to(WIKI_DIR.resolve())
        # Strip .md extension for wiki links (router adds it back)
        path_str = str(rel).replace("\\", "/")
        if path_str.endswith(".md"):
            path_str = path_str[:-3]
        return f"/wiki/{path_str}"
    except ValueError:
        pass
    # Then try raw directory (keep extension for raw files)
    try:
        rel = resolved.relative_to(RAW_DIR.resolve())
        return f"/raw/{rel}".replace("\\", "/")
    except ValueError:
        return href


def render_md(path: Path) -> str:
    if not path.exists():
        return "<p><em>Page not found.</em></p>"
    return render_md_text(path.read_text(encoding="utf-8", errors="replace"), path)


def render_md_text(text: str, link_base: Path) -> str:
    """Render page markdown to HTML, resolving relative .md links against `link_base`.

    Split out of render_md so a stored REVISION can be rendered too. The revision file
    lives at wiki/.history/<relpath>/<ts>.md, so rendering it by its own path would resolve
    `../entities/foo.md` against the history store and every link on the page would break.
    The base is the live page, which is where those links were written to work from.
    """
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
    path = link_base
    # Drop the page's own H1. Every wiki page carries one so the file reads correctly in
    # any markdown viewer, but this template already prints the title in its top bar, and
    # rendering both shows the name twice. The file is canonical; this is presentation.
    text = _H1_RE.sub("", text, count=1)
    text = _ensure_blank_line_before_lists(text)
    html = md_lib.markdown(text, extensions=_MD_EXTENSIONS)
    html = re.sub(
        r'href="([^"]*.md[^"]*)"',
        lambda m: f'href="{_rewrite_md_link(m.group(1), path)}"',
        html,
    )
    return html


_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")


def _strip_internal_links(text: str) -> str:
    """Unwrap every markdown link that doesn't point at the open internet, leaving just
    its display text. Used only for the public share view: every internal wiki link
    (`../entities/foo.md`, an autolinked `## Sources` entry, anything relative) points at
    a page behind login that a share recipient can't reach anyway, and the raw path would
    leak the private wiki's structure. A genuine http(s)/mailto link — the source
    article's own citations, say — is left as a real, working link.
    """
    def _repl(m):
        label, target = m.group(1), m.group(2).strip()
        if re.match(r"^(https?://|mailto:)", target, re.IGNORECASE):
            return m.group(0)
        return label
    return _MD_LINK_RE.sub(_repl, text)


def render_md_shareable(path: Path) -> str:
    """Like render_md, but for the public, unauthenticated /share/<token> view: every
    internal wiki link is stripped to plain text rather than rewritten to an app URL."""
    if not path.exists():
        return "<p><em>Page not found.</em></p>"
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
    text = _H1_RE.sub("", text, count=1)   # share.html prints the title itself
    text = _strip_internal_links(text)
    text = _ensure_blank_line_before_lists(text)
    return md_lib.markdown(text, extensions=_MD_EXTENSIONS)


def _links_to_plain_text(text: str) -> str:
    """Like _strip_internal_links, but for output with no hyperlinks at all (plain text
    has no href to carry a URL in) — an external link keeps its URL visible in
    parentheses so it's still usable after pasting; an internal one is just its label."""
    def _repl(m):
        label, target = m.group(1), m.group(2).strip()
        if re.match(r"^(https?://|mailto:)", target, re.IGNORECASE):
            return f"{label} ({target})" if target.lower() != label.lower() else label
        return label
    return _MD_LINK_RE.sub(_repl, text)


def render_md_plaintext(path: Path) -> str:
    """Page content as clean plain text: title, links resolved per _links_to_plain_text
    (external kept and visible, internal dropped), markdown syntax removed — meant for
    pasting into an email or anywhere else that isn't rendering markdown."""
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8", errors="replace")
    meta, _ = _parse_frontmatter(raw)
    body = re.sub(r"^---\s*\n.*?\n---\s*\n", "", raw, flags=re.DOTALL)
    body = _links_to_plain_text(body)

    lines = []
    for line in body.split("\n"):
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            lines.append(m.group(2).strip())
            continue
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)   # **bold**
        line = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", r"\1", line)  # *italic*
        line = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"\1", line)  # _italic_
        line = re.sub(r"`([^`]+)`", r"\1", line)        # `code`
        line = re.sub(r"^>\s?", "", line)                # > blockquote
        lines.append(line.rstrip())
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()

    title = path.stem.replace("-", " ").title()
    parts = [title, ""]
    url = meta.get("url", "").strip()
    if url:
        parts += [f"Original article: {url}", ""]
    parts.append(body)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Share links — public, unauthenticated, opt-in per page
# ---------------------------------------------------------------------------
# A page is only ever reachable via /share/<token> after an explicit Share click on
# that specific page — never by guessing or deriving from its normal /wiki/ path, which
# stays behind login like everything else. Same storage convention as auth.py's
# wiki/.user.json etc.: small JSON file inside wiki/, already covered by the FreeBSD
# service's `chown -R www wiki/` (contrib/freebsd/rc.d/lobotomy), and never matched by
# the *.md glob that feeds the title map or the wiki index, so it's otherwise invisible
# to the rest of the app.

_SHARE_TOKENS_FILE = WIKI_DIR / ".share_tokens.json"


def _load_share_tokens() -> dict:
    try:
        return json.loads(_SHARE_TOKENS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_share_tokens(tokens: dict) -> None:
    _SHARE_TOKENS_FILE.write_text(json.dumps(tokens, indent=2), encoding="utf-8")


def _share_token_for_path(wiki_rel: str) -> "str | None":
    for token, entry in _load_share_tokens().items():
        if entry.get("path") == wiki_rel:
            return token
    return None

def render_md_raw(text: str) -> str:
    """Render markdown from string content (for raw files)."""
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
    text = _ensure_blank_line_before_lists(text)
    html = md_lib.markdown(text, extensions=_MD_EXTENSIONS)
    return html

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Inbox helpers
# ---------------------------------------------------------------------------

def _fetch_and_patch(dest: "pathlib.Path", url: str, expect_body: str = None) -> None:
    """Background thread: fetch url, rewrite dest with content, clear fetch_failed.

    **It must not overwrite what the user wrote while the fetch was in flight.** Saving a
    URL returns immediately and fetches in the background, which is right — but the user
    is then looking at a reading-list row they can open and paste the article into, and
    seconds later this thread landed and replaced their text with the site's boilerplate.
    Reproduced: paste, save, wait for the fetch, and the pasted story is gone. No error, no
    history entry under raw/, nothing to say where it went. That is almost certainly the
    "it won't let me add the story content" report — intermittent because it depends on
    whether the fetch lands before or after the paste.

    `expect_body` is the body this capture wrote. If the file no longer carries it, somebody
    else has written since and the fetch result is stale by definition — drop it. Comparing
    the body rather than an mtime or a flag keeps the test exact: a slow fetch that lands
    after an edit is the only case it skips.
    """
    import threading
    def _run():
        text, err = _clip_fetch(url)
        try:
            raw = dest.read_text(encoding="utf-8", errors="replace")
            fm, body = _parse_frontmatter(raw)
            if expect_body is not None and body.strip() != expect_body.strip():
                log.info("_fetch_and_patch: %s was edited while fetching — keeping the "
                         "text that is there, discarding the fetch", dest.name)
                return
            if text:
                # Update title from content if still a URL-derived fallback
                if not fm.get("title") or fm.get("title") == url:
                    for line in text.splitlines():
                        line = line.strip().lstrip("#").strip()
                        if line and not line.startswith("<"):
                            fm["title"] = line[:120]
                            break
                fm.pop("fetch_failed", None)
                new_body = text
            else:
                fm["fetch_failed"] = True
                new_body = body  # leave existing placeholder
            # Reconstruct frontmatter
            lines = ["---"]
            for k, v in fm.items():
                if isinstance(v, bool):
                    lines.append(f"{k}: {'true' if v else 'false'}")
                elif isinstance(v, list):
                    lines.append(f"{k}: {json.dumps(v)}")
                else:
                    lines.append(f"{k}: {fm_quote(str(v))}" if k == "title"
                                 else f"{k}: {v}")
            lines += ["---", ""]
            _atomic_write(dest, "\n".join(lines) + (new_body or ""))
            log.info("_fetch_and_patch: %s fetched ok=%s", dest.name, bool(text))
        except Exception as e:
            log.warning("_fetch_and_patch: failed to patch %s: %s", dest.name, e)
    threading.Thread(target=_run, daemon=True, name=f"fetch-{dest.stem}").start()


def _clip_fetch(url: str) -> "tuple[str | None, str | None]":
    """Fetch a URL and return (clean_text, error). Uses stdlib only."""
    import urllib.request
    import urllib.error
    from html.parser import HTMLParser

    class _Reader(HTMLParser):
        SKIP  = {"script", "style", "noscript", "nav", "header", "footer",
                 "aside", "template", "form", "button"}
        BLOCK = {"p", "div", "br", "h1", "h2", "h3", "h4", "h5", "h6",
                 "li", "tr", "blockquote", "article", "section", "pre"}

        def __init__(self):
            super().__init__()
            self._skip = 0
            self.parts = []

        def handle_starttag(self, tag, attrs):
            if tag in self.SKIP:
                self._skip += 1
            elif tag in self.BLOCK and not self._skip:
                self.parts.append("\n\n")

        def handle_endtag(self, tag):
            if tag in self.SKIP and self._skip:
                self._skip -= 1

        def handle_data(self, data):
            if not self._skip:
                self.parts.append(data)

    headers = {
        "User-Agent":              "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept":                  "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
        "Accept-Language":         "en-US,en;q=0.9",
        "Accept-Encoding":         "identity",
        "Sec-Fetch-Dest":          "document",
        "Sec-Fetch-Mode":          "navigate",
        "Sec-Fetch-Site":          "none",
        "Sec-Fetch-User":          "?1",
        "Upgrade-Insecure-Requests": "1",
        "Connection":              "keep-alive",
        "Cache-Control":           "max-age=0",
        "Pragma":                  "no-cache",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            ct  = resp.headers.get("Content-Type", "")
            raw = resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        return None, str(e)

    if "html" in ct.lower():
        parser = _Reader()
        try:
            parser.feed(raw.decode("utf-8", errors="replace"))
        except Exception as e:
            log.debug("HTML parse warning for %s: %s", url, e)
        # Strip trailing spaces/tabs on every line BEFORE collapsing blank runs.
        # handle_data appends the whitespace BETWEEN tags, so a source indented like
        # ordinary HTML produces "\n\n  \n\n    \n\n" — lines that look blank but are
        # not, which \n{3,} cannot match because the spaces sit between the newlines.
        # Measured on three paragraphs of normally-indented HTML: ELEVEN blank-looking
        # lines. That is not only ugly in the reader, it is the text every ingest round
        # re-sends to the model.
        #
        # Trailing-only, never leading: an indented line that HAS content is a code
        # sample, and flattening it would be a worse fault than the one being fixed.
        text = re.sub(r"[ \t]+(?=\n)|[ \t]+$", "", "".join(parser.parts))
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        # A site that renders its copy out of embedded JSON leaves `’` in the HTML as
        # six literal characters, and `handle_data` decodes HTML entities, not JavaScript
        # escapes. That text is the capture: `_fetch_and_patch` takes its FIRST LINE as the
        # reading-list title, `list_inbox` takes three lines as the excerpt, and every
        # ingest round re-sends the whole thing to the model. Decoded here so a new capture
        # is clean ON DISK, which is the same reason the blank-line collapse above is here
        # rather than only in the reader.
        text = _decode_stray_escapes(text)[0]
        if not text:
            return None, "No text extracted — site may require JavaScript or be paywalled"
        return text[:100_000], None
    else:
        text = _decode_stray_escapes(
            raw.decode("utf-8", errors="replace"))[0][:100_000]
        if text.startswith('�'):  # Unicode replacement character, likely binary garbage
            return None, "Response appears to be binary or unreadable"
        return text, None


_src_index_cache: "tuple | None" = None     # (directory key, the map) or None


def _sources_dir_key() -> tuple:
    """A cheap fingerprint of `wiki/sources/`: (directory mtime, number of entries).

    Two syscalls, against the 1,500 file reads the map itself costs. A directory's mtime
    moves when an entry is created, deleted or renamed, which — because **a source page is
    immutable once written** — is exactly when the raw_source → page mapping can change.
    """
    sdir = WIKI_DIR / "sources"
    try:
        with os.scandir(sdir) as it:
            n = sum(1 for _ in it)
        return (sdir.stat().st_mtime_ns, n)
    except OSError:
        return ()


def _raw_source_index():
    """raw_source: value -> wiki/sources page path, built in one pass and then cached.

    Resolving this per inbox item meant reading and parsing every page in
    wiki/sources/ once per wikified item — 90 items against a few thousand source
    pages is hundreds of thousands of reads to build the same mapping 90 times.
    The map is the same for every item, so it is built once per request.

    **And then once per REQUEST was still the wrong unit, which is what made sharing an
    article time out.** Measured: one `/inbox/list` cost **1,590 file reads**, 1,500 of
    them this map — and `/inbox` polls that route every 8 seconds per visible tab. One
    call is 93ms and harmless; six at once took **3.5 seconds each**, which is worse than
    serialising them, because every one of those thousands of tiny reads hands the GIL
    over and back. A POST arriving in the middle of that convoy waits behind all of it,
    and the iOS share sheet gives up long before a 40-minute ingest does.

    **This entry used to say a cache was impossible**: *"deliberately NOT cached across
    requests — the polling exists to notice items that have just been wikified, so a cache
    would break the feature it serves."* That is true of a cache keyed on TIME and false of
    one keyed on the directory. What the poll must notice is an item becoming wikified —
    and an article becomes wikified by an ingest **creating its source page**, which changes
    `wiki/sources/`, which invalidates this. The thing the cache must not hide is the thing
    that unavoidably invalidates it, so the feature survives.

    The per-item `wikified:` flag is still read from every raw file on every listing, and
    deliberately so: it lives in the raw frontmatter, 90 reads rather than 1,500, and it is
    the other half of noticing.

    Returns a read-only view, because the map is now shared between requests and a caller
    that mutated it would corrupt every later listing.
    """
    global _src_index_cache
    key = _sources_dir_key()
    cached = _src_index_cache
    if cached is not None and cached[0] == key and key:
        return cached[1]

    idx = {}
    sdir = WIKI_DIR / "sources"
    if not sdir.is_dir():
        return types.MappingProxyType(idx)
    for wf in sdir.glob("*.md"):
        try:
            wm, _ = _parse_frontmatter(wf.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        rs = (wm.get("raw_source") or "").strip()
        # First page wins, matching the old loop's break on the first match.
        if rs and rs not in idx:
            idx[rs] = str(wf.relative_to(WIKI_DIR))
    view = types.MappingProxyType(idx)
    # One assignment of one tuple: another thread reads either the old pair or the new
    # one, never a half-built map. Rebuilding it twice under a race costs a duplicate
    # scan and nothing else, which is cheaper than holding a lock across 1,500 reads.
    _src_index_cache = (key, view)
    return view


def _raw_items() -> list:
    """Every reading-list file, as (path, frontmatter, body). One pass over raw/.

    Used by the add path to answer "is this already here?", and only there — it is NOT on
    the 8-second poll, so the per-file frontmatter parse is paid once when you save a
    story rather than continuously. Keeping it off the poll is the whole reason this is
    separate from `list_inbox`, which does much more and is the one hot path in this file.
    """
    out = []
    if not RAW_DIR.is_dir():
        return out
    for f in sorted(RAW_DIR.iterdir()):
        if not f.is_file() or f.name.startswith(".") or f.name == "index.md":
            continue
        try:
            fm, body = _parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        out.append((f, fm or {}, body or ""))
    return out


# Tracking parameters, dropped when COMPARING two capture URLs. Deliberately a fixed list
# of known-meaningless names rather than "strip the query string": plenty of sites put the
# article's identity in a parameter (`?id=`, `?story=`, `?p=`), and treating two different
# articles as one would lose the second silently — the very failure this is here to stop.
_TRACKING_PARAMS = frozenset(
    "fbclid gclid dclid msclkid igshid mc_cid mc_eid _ga _gl ref_src ref_url "
    "spm scm share_id".split())


def _dupe_url_key(url: str) -> str:
    """A capture URL reduced to what decides whether two captures are the same article.

    **For comparison only — the URL stored on the item is always what was captured.** The
    same shape as `_norm_prose`: compare normalized, store verbatim.

    `_normalize_capture_url` does NOT do this. It unwraps Firefox's `about:reader?url=…`
    wrapper and nothing else, so a story shared from Twitter with `?utm_source=` on the end
    read as a brand-new article. (This comment used to claim that function handled tracking
    links; it does not, and the two tests asserting it failed.)

    Scheme, a leading `www.`, host case, a trailing slash, the fragment and the tracking
    parameters above all come off. Everything else stays, including any parameter not on
    that list.
    """
    import urllib.parse
    u = (_normalize_capture_url(url) or "").strip()
    if not u:
        return ""
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return u.lower()
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")]
    query = urllib.parse.urlencode(sorted(kept))
    path = p.path.rstrip("/")
    return f"{host}{path}" + (f"?{query}" if query else "")


def _find_existing_capture(url: str = "", content: str = ""):
    """The reading-list file that already holds this URL or this exact text, or None.

    **`/inbox/add` had no duplicate check of any kind**, and the reason that did not show
    up as duplicate ROWS is worse than duplicate rows would have been: the destination
    filename is derived deterministically from the URL (or from the first 60 characters of
    the text), so a second add resolved to the same path and `_atomic_write` silently
    overwrote it. Measured, all three with `{"ok": true}` returned:

      * Re-adding a URL already in the list reset a `wikified: true` capture to
        `wikified: false` — an article already folded into the wiki reappears as unread,
        and wikifying it again is another ~40-minute ingest of a source already ingested.
      * Re-adding a URL whose article text you had pasted in by hand REPLACED that text
        with an empty `fetch_failed: true` placeholder. The paste was gone.
      * Two genuinely DIFFERENT articles pasted from one site collapsed into one file,
        because the slug comes from the first 60 characters and a site's chrome ("Skip to
        content Skip to site index Sections Search Subscribe…") runs to 151 before the
        headline. The first article was destroyed with nothing reported.

    Matching is by `_dupe_url_key` first — the same story reached by a share link with
    `?utm_source=` on it is the same story. Failing that, by body text with whitespace
    collapsed, which catches pasting the same article twice when the second copy picked up
    different line wrapping.
    """
    want_url = _dupe_url_key(url) if url else ""
    want_body = " ".join(content.split()) if content else ""

    if want_url and not want_body:
        # A URL match needs the `url:` field and nothing else, so only the frontmatter is
        # read. The bodies here are whole articles — measured at 600 items this scan was
        # 60MB of reads to compare one field per file.
        for f, fm in _raw_frontmatter_items():
            have = (fm.get("url") or "").strip().strip('"\'')
            if have and _dupe_url_key(have) == want_url:
                try:
                    _fm, body = _parse_frontmatter(
                        f.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    _fm, body = fm, ""
                return f, fm, body or ""
        return None

    for f, fm, body in _raw_items():
        if want_url:
            have = (fm.get("url") or "").strip().strip('"\'')
            if have and _dupe_url_key(have) == want_url:
                return f, fm, body
        if want_body and " ".join(body.split()) == want_body:
            return f, fm, body
    return None


def _fm_line_value(value: str, limit: int = 300) -> str:
    """A caller-supplied string, safe to interpolate as a frontmatter scalar.

    **Whitespace is collapsed before quoting, and that is the half `fm_quote` cannot do.**
    It escapes `"` and `\\`, which is what stops a title ending the scalar early — but a
    NEWLINE inside the value still ends the line, and every reader of this frontmatter
    parses it line by line, so `title: "Part One\\nurl: evil"` injects a field. `/save`
    collapsed whitespace and then flattened quotes to apostrophes; `/api/push` did neither
    and interpolated straight into `"{title}"`, which is the exact defect `fm_quote` was
    written for, still live on the one route an outside caller can reach.
    """
    return fm_quote(re.sub(r"\s+", " ", str(value)).strip()[:limit])


# One capture at a time. The duplicate check and the write are two steps, and the
# bookmarklet fires TWO requests for one article whenever its deadline expires — the
# beacon plus the fallback. Observed in a live log, both answering inside one second:
#
#   20:37:02  GET /save?...&beacon=1  -> 200   wrote ...the-new-york-times.md
#   20:37:02  GET /save?...           -> 302   wrote ...the-new-york-times-2.md
#
# Each checked for a duplicate before the other had written, so both passed and the
# reading list got two copies of one article. `_unique_raw_name` is what kept it from
# being an overwrite — the protection working — but two items is still wrong. The lock
# makes check-and-write one step; it is held across a few file reads and one write, never
# across a network fetch (that is handed to a thread), so it cannot stall the server.
_capture_lock = threading.Lock()

#: Name given to the thread that captures a bookmarklet beacon's article, so anything
#: outside the request can wait for it — see the comment at its one use.
_BEACON_THREAD = "beacon-capture"


def _capture_article(url: str = "", *, title: str = "", content: str = "",
                     source: str = "manual", author: str = "", tags=(),
                     filename: str = "") -> dict:
    """Put an article into the reading list. The one implementation behind every door.

    Asked, looking at the three of them: *"do we need all those routes to do the same
    thing? web is that different than shortcut method?"* The **entry points** have to
    differ, and cannot be merged:

      `/inbox/add`   own origin, session cookie, POST JSON. Also takes pasted TEXT, which
                     is a genuinely different operation and stays in that route.
      `/save`        must be a GET that answers with an image: the bookmarklet runs on the
                     article's own origin, where CORS blocks `fetch` and a POST outright,
                     and only an `<img>` reliably gets through. That is its whole design.
      `/api/push`    POST with `Authorization: Bearer`, for the iOS Shortcut and any other
                     client. No session exists to authenticate against.
      `/api/inbound-email`
                     a mail provider's webhook. Found while unifying the other three —
                     a FOURTH copy, with every defect listed below and one of its own: it
                     wrote with `dest.write_text()` rather than `_atomic_write`, so it
                     bypassed the single write chokepoint — no atomic replace, and none of
                     the ownership inheritance that lets this tree be written by root
                     beside a server running as another user. (It did pass
                     `errors="replace"`, so the surrogate hazard was covered.) An email
                     SUBJECT is also the one value in this family a stranger picks freely,
                     and it was interpolated into `title: "{title}"` unescaped.

    The **work** behind them was identical and written three times, and every bug found in
    this family came from exactly that: the duplicate check disagreed (two routes compared
    the stored URL verbatim while the web form compared `_dupe_url_key`, so a link shared
    with `?utm_source=` was deduped by one door and saved twice by another); two routes
    omitted `expect_body=""` and could let a background fetch overwrite a pasted article;
    `/api/push` interpolated a caller's title straight into `"{title}"`; and two of them
    minted their own collision filename instead of `_unique_raw_name`. Three transports,
    one behaviour — so the drift is now impossible rather than repaired in three places.

    Returns a result the caller renders in its own idiom: JSON, a 1×1 GIF, or a redirect.
    """
    url = _normalize_capture_url(re.sub(r"\s+", "", url or ""))
    if not url and not content.strip():
        return {"error": "Provide url, content, or both"}
    if not url and not title.strip():
        return {"error": "title is required when url is not provided"}
    with _capture_lock:
        return _capture_article_locked(url, title=title, content=content, source=source,
                                       author=author, tags=tags, filename=filename)


def _capture_article_locked(url: str, *, title: str, content: str, source: str,
                            author: str, tags, filename: str) -> dict:
    """The body of `_capture_article`, run under `_capture_lock`. Split out so the
    check-and-write pair cannot be interleaved by a second request for the same URL."""

    # Already here? Report it, never rewrite it — editing is a separate route, so the add
    # path has no business overwriting anything. The one exception is a capture that
    # fetched NOTHING and has never been touched since: re-sharing that URL is how you ask
    # for another go, and there is no text to lose.
    #
    # That exception used to be the web form's alone, so an article whose fetch failed
    # could never be retried from the share sheet — it answered "Already saved" and left
    # the empty item sitting there. The reasoning never had anything to do with which door
    # you came through.
    dup = _find_existing_capture(url=url) if url else None
    if dup:
        f, fm, body = dup
        wikified = str(fm.get("wikified", "")).strip().lower() in ("true", "1", "yes")
        shown = (fm.get("title") or f.name).strip().strip('"\'')
        if body.strip() or wikified:
            log.info("capture: %s is already in the reading list as %s — not rewriting",
                     url, f.name)
            return {"duplicate": True, "path": f, "title": shown, "wikified": wikified}
        log.info("capture: %s is an empty capture — retrying the fetch", f.name)
        _fetch_and_patch(f, url, expect_body="")
        return {"duplicate": True, "refetched": True, "path": f, "title": shown,
                "wikified": False}

    if not title:
        title = (url.rstrip("/").split("/")[-1].split("?")[0]
                 .replace("-", " ").replace("_", " ") or url)
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower())[:60].strip("-") or "article"
    dest = RAW_DIR / _unique_raw_name(filename or f"{slug}.md")

    needs_fetch = bool(url) and not content.strip()
    today = datetime.date.today().isoformat()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    fm = ["---", f"title: {_fm_line_value(title)}"]
    if url:
        fm.append(f"url: {url}")
    fm += [f"saved: {today}", f"added: {now}", "wikified: false",
           f"source: {_fm_line_value(source, 120)}"]
    if needs_fetch:
        fm.append("fetch_failed: true")
    if author:
        fm.append(f"author: {_fm_line_value(author, 200)}")
    if tags:
        fm.append(f"tags: {json.dumps([str(t) for t in tags])}")
    fm += ["---", ""]
    _atomic_write(dest, "\n".join(fm) + (content or ""))

    if needs_fetch:
        # expect_body="" — the body this capture wrote. The fetch may only land while the
        # file still holds it, so a fetch in flight cannot overwrite an article the user
        # pasted in the meantime. Two of the three doors used to omit this.
        _fetch_and_patch(dest, url, expect_body="")
    return {"created": True, "path": dest, "title": title, "fetch_failed": needs_fetch}


_FM_PREFIX_BYTES = 8192


def _read_capture_for_listing(f):
    """Enough of a capture to draw its row: frontmatter, and the top of the body.

    Reported as *"hitting the back button took 46 seconds"* and, once slow GETs were
    logged, `GET /reading-list -> 200 in 18043ms` — **while the server was mostly idle**,
    sitting in the ingest's pacing sleep between rounds. That rules out CPU contention and
    leaves I/O, which is the one thing a warm-cache development machine cannot show: every
    model of this ran in tens of milliseconds here and the jail took eighteen seconds.

    **Measured: one `/reading-list` load read 8.2 MB — 100% of the reading list — to
    display a title and a 200-character excerpt per row.** `list_inbox` called
    `read_text()` on every capture, and a capture is a whole news article. Warm that is
    25ms; cold, across 222 files, with an ingest writing a history snapshot per page
    alongside it, it is physical seeks.

    A row needs the frontmatter, the first three non-blank body lines, and whether there
    is any body at all, so a bounded prefix covers it — the same trade
    `_raw_frontmatter_items` already makes one function below.

    **Two fallbacks, and the second is the one that matters.** Frontmatter that does not
    close inside the prefix means every field is a guess, so read the file. And finding no
    qualifying body line inside the prefix would report `has_content: False` for an
    article that HAS content — hiding its Read button and making a saved story look
    empty — so that reads the file too. The cheap path may be slow; it may not be wrong.
    """
    try:
        with f.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(_FM_PREFIX_BYTES)
            complete = fh.read(1) == ""
    except OSError:
        return "", {}, ""

    def _split(t):
        try:
            return _parse_frontmatter(t)
        except Exception:
            return {}, t

    fm, body = _split(head)
    if complete:
        return head, fm, body

    # Frontmatter opened and did not close inside the prefix: nothing parsed is reliable.
    unterminated_fm = head.lstrip().startswith("---") and not fm
    # No body line yet, but there is more file — the article may be entirely past here.
    no_body_yet = not any(
        l.strip() and not l.startswith("#") and not l.startswith("<!--")
        and "Content could not be fetched" not in l
        for l in body.splitlines())
    if unterminated_fm or no_body_yet:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return head, fm, body
        fm, body = _split(text)
        return text, fm, body
    return head, fm, body


def _raw_frontmatter_items():
    """Every reading-list file as (path, frontmatter), reading only the frontmatter.

    `_raw_items()` reads each file whole because the add path's paste comparison needs the
    body. A URL comparison does not, and the bodies are whole articles: at 600 captures
    that is ~60MB of reads to look at one field per file. This reads a bounded prefix
    instead.

    A file whose closing `---` is not inside that prefix falls back to a full read, so a
    capture with enormous frontmatter is handled correctly rather than skipped — being
    wrong about whether an article is already saved is how `/inbox/add` destroyed one.
    """
    if not RAW_DIR.is_dir():
        return
    for f in sorted(RAW_DIR.iterdir()):
        if not f.is_file() or f.name.startswith(".") or f.name == "index.md":
            continue
        try:
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                head = fh.read(_FM_PREFIX_BYTES)
        except OSError:
            continue
        if head.startswith("---") and "\n---" not in head[3:]:
            try:                      # frontmatter runs past the prefix: read it properly
                head = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        try:
            fm, _body = _parse_frontmatter(head)
        except Exception:
            fm = {}
        yield f, fm or {}


def _unique_raw_name(name: str) -> str:
    """`name`, or the first `-2`, `-3`… variant that is free.

    The add path must never overwrite: a story already in the list is either a duplicate
    (reported, not rewritten) or a DIFFERENT story whose slug happened to collide, and
    silently replacing the latter is how one paste destroys another. Editing an item is a
    separate route, so nothing here has any business clobbering a file.
    """
    dest = RAW_DIR / name
    if not dest.exists():
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    for n in range(2, 1000):
        cand = f"{stem}-{n}" + (f".{ext}" if ext else "")
        if not (RAW_DIR / cand).exists():
            return cand
    return f"{stem}-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}" + (f".{ext}" if ext else "")


def list_inbox(show_archived: bool = False) -> list:
    # Which articles the queue is holding, asked ONCE for the whole listing rather than
    # per item — the same reason the source-page map is built once here. `ingest:<name>`
    # is the key `wikifyItem` and `process-all` both submit under, so this is the same
    # fact the dedupe guard uses, not a second opinion about it.
    try:
        _in_flight = job_queue.in_flight()
    except Exception:
        _in_flight = {}
    candidates = []
    if RAW_DIR.is_dir():
        candidates += [
            f for f in RAW_DIR.iterdir()
            if f.is_file() and not f.name.startswith(".") and f.name != "index.md"
        ]
    items = []

    # Read and parse each raw file ONCE. The sort key, the excerpt and the
    # wikified/archived flags all used to read and parse it separately, so every
    # file was read three times per page load.
    parsed = []
    for f in candidates:
        text, fm, body = _read_capture_for_listing(f)
        parsed.append((f, text, fm, body))

    def _inbox_sort_key(item):
        f, _text, fm, _body = item
        v = fm.get("added") or fm.get("saved") or ""
        if v:
            return str(v)
        import datetime as _dt
        return _dt.datetime.fromtimestamp(f.stat().st_mtime).isoformat()

    # Memoized rather than called per item: `_raw_source_index` is cheap on a warm cache
    # and still costs two syscalls to re-check its validity key, and this listing asks
    # once per WIKIFIED item. Built at most once per listing, and only if one is.
    _src_cache = []

    def _src():
        if not _src_cache:
            _src_cache.append(_raw_source_index())
        return _src_cache[0]

    for f, text, fm, body in sorted(parsed, key=_inbox_sort_key, reverse=True):
        if not f.is_file() or f.name.startswith("."):
            continue

        item = _inbox_item(f, text, fm, body, _in_flight, _src)
        if item["archived"] and not show_archived:
            continue
        items.append(item)
    return items


def _inbox_item(f, text: str, fm: dict, body: str, in_flight: dict, src_index) -> dict:
    """One reading-list row, as both the listing and `/inbox/add` report it.

    Hoisted out of `list_inbox` so a just-saved article can be rendered from the reply
    to the save itself. The row the browser inserts then cannot differ from the row the
    next poll would have drawn, because the same code builds both — the rule this file
    keeps relearning, and the reason `first_desc_line` was hoisted for hover cards.

    `src_index` is a CALLABLE, not the map: building it is the expensive half and only a
    wikified item needs it, so an unwikified listing must not pay for it.
    """
    has_content = False
    source_url  = ""
    if f.suffix == ".url":
        lines      = [l.strip() for l in text.splitlines() if l.strip()]
        title      = lines[0][:100] if lines else f.stem
        url_line   = next((l for l in lines if l.startswith("URL:")), "")
        source_url = url_line[4:].strip()
        excerpt    = source_url
    else:
        # Frontmatter was already stripped when the file was read above.
        meta         = fm
        source_url   = meta.get("url", "")
        fetch_failed = bool(meta.get("fetch_failed"))
        title        = meta.get("title", "").strip() or f.stem
        title        = title[:100]
        # Exclude fetch-failure placeholder lines from content check
        lines = [
            l.strip() for l in body.splitlines()
            if l.strip() and not l.startswith("#") and not l.startswith("<!--")
               and "Content could not be fetched" not in l
        ]
        has_content = bool(lines) and not fetch_failed
        if fetch_failed or not lines:
            excerpt = source_url or ""
        else:
            excerpt = " ".join(lines[:3])[:200]

    # Everything already captured still carries its literal `’`, and **raw/ is
    # immutable** — a listing must never rewrite the files it is listing, the same rule
    # `inbox_view` follows for the blank-line collapse. So the capture path above fixes
    # new stories on disk and this fixes the display of every story already here.
    #
    # Cheap enough for the 8-second poll: `_decode_stray_escapes` returns on a `"\\u"
    # not in text` substring test, so a clean item pays one scan of a 100-character
    # title and a 200-character excerpt — not of the article.
    title   = _decode_stray_escapes(title)[0]
    excerpt = _decode_stray_escapes(excerpt)[0]

    mtime = datetime.date.fromtimestamp(f.stat().st_mtime).isoformat()
    wiki_path = ""
    # archived used to be assigned only inside a try/except that swallowed
    # everything, so a read failure reached the item dict below with the name
    # unbound and took the whole page down with a NameError.
    wikified = bool(fm.get("wikified"))
    archived = bool(fm.get("archived"))
    if wikified:
        wiki_path = src_index().get(str(f.relative_to(REPO_ROOT)), "")
    return {
        "name":        f.name,
        "title":       title,
        "excerpt":     excerpt,
        "date":        mtime,
        "has_content": has_content,
        "source_url":  source_url,
        "ext":         f.suffix,
        "wikified":    wikified,
        "wiki_path":   wiki_path,
        "archived":    archived,
        # "" | "queued" | "running". The server's answer, so a page load, a poll and
        # a Clear Queue all agree — the browser used to infer it from what it had
        # itself started, which no reload could recover and no drain could correct.
        "ingest":      in_flight.get(f"ingest:{f.name}", ""),
    }
    return items

# ---------------------------------------------------------------------------
# Wiki navigation helpers
# ---------------------------------------------------------------------------

def wiki_sections() -> list:
    pages = []
    for name, label in [
        ("index.md",        "Index"),
        ("log.md",          "Log"),
    ]:
        if (WIKI_DIR / name).exists():
            pages.append({"path": name, "label": label})
    pages.append({"path": "tags", "label": "Tags"})
    for d in ["sources", "entities", "concepts", "synthesis"]:
        dpath = WIKI_DIR / d
        if dpath.is_dir():
            # Only show the tab if the directory has content beyond the stub index.md —
            # which needs ONE entry, not all of them. This built a list of every page in
            # the directory and then used it as a boolean: at 13,000 pages that is a full
            # directory walk per page VIEW, measured at 19ms, about 40% of the cost of
            # rendering a page at all. `next` stops at the first hit.
            if next((f for f in dpath.glob("*.md") if f.name != "index.md"), None):
                pages.append({"path": d + "/", "label": d.title()})
    return pages

# ---------------------------------------------------------------------------
# Main routes
# ---------------------------------------------------------------------------

@app.route("/")
@require_login
def index():
    return redirect(url_for("chat"))


@app.route("/chat")
@require_login
def chat():
    display = load_display_log()
    return render_template("chat.html", history=display)


@app.route("/chat/send", methods=["POST"])
@require_login
def chat_send():
    data       = request.get_json(silent=True) or {}
    message    = (data.get("message") or "").strip()
    inbox_file = (data.get("inbox_file") or "").strip()
    if not message:
        return {"error": "Empty message"}, 400

    client, model, error = get_client_and_model()
    if error:
        return {"error": error}, 503

    sys_prompt = system_prompt()
    history    = load_history()
    if not history:
        history = [
            {"role": "user",      "content": orientation_message()},
            {"role": "assistant", "content": "Oriented. Ready."},
        ]
    # Pre-load inbox file so the AI skips its read_file round-trip.
    _inbox_setup = None
    if inbox_file:
        inbox_path = RAW_DIR / Path(inbox_file).name
        try:
            file_content = inbox_path.read_text(encoding="utf-8", errors="replace")
            message = (
                f'{message}\n\n'
                f'The complete contents of that file are below — this is the whole source. '
                f'That satisfies Step 2: do NOT call read_file on it, go straight to Step 3.\n\n'
                f'<file path="raw/{inbox_path.name}">\n{file_content}\n</file>'
            )
            # Prime the globals that _create_file uses for url: and raw_source: fallbacks.
            # Without this, the LLM skips read_file (content already injected) so the
            # globals never get set and frontmatter ends up missing both fields.
            import agent as _agent
            import re as _re
            stripped = file_content.strip()
            _inbox_path_str = str(inbox_path.resolve().relative_to(REPO_ROOT.resolve()))
            _inbox_url = ""
            if stripped.startswith("http") and "\n" not in stripped:
                _inbox_url = stripped
            else:
                _m = _re.search(r'^url:\s*["\']?([^\s"\'\n]+)', file_content, _re.MULTILINE)
                if _m:
                    _inbox_url = _m.group(1).strip()
            _inbox_setup = lambda _p=_inbox_path_str, _u=_inbox_url: _agent.init_session(inbox_path=_p, inbox_url=_u)
        except OSError:
            _inbox_setup = None  # file unreadable — AI will fall back to read_file normally

    history.append({"role": "user", "content": message})

    def on_done(messages):
        save_history(messages, source="inbox" if inbox_file else "chat")
        if inbox_file:
            ingested = any(
                isinstance(m.get("content"), str) and m["content"].startswith("__ingested__:1")
                for m in messages
                if m.get("role") == "system"
            )
            if ingested:
                # Belt-and-suspenders: never mark wikified if the raw file still has
                # fetch_failed set (agent may have called done(ingested=1) despite no content).
                raw_path = RAW_DIR / Path(inbox_file).name
                try:
                    raw_fm, _ = _parse_frontmatter(raw_path.read_text(encoding="utf-8", errors="replace"))
                    if raw_fm.get("fetch_failed"):
                        log.warning("on_done: refusing to mark wikified — fetch_failed=true in %s", inbox_file)
                        ingested = False
                except Exception:
                    pass
            if ingested:
                _mark_inbox_wikified(inbox_file)
            else:
                log.warning("on_done: inbox_file=%s but no __ingested__:1 in messages — not marking wikified", inbox_file)

    log.info("Chat send: model=%s history_len=%d", model, len(history))
    # One ingest per article. Two Wikify clicks — a double click, a second tab, a reload
    # that re-enabled the button — used to queue two full runs of the same work, and at
    # max_rpm: 1 the second is another ~40 minutes of a per-day quota spent re-deriving
    # what the first already wrote. A plain chat message carries no key and is never
    # deduplicated: repeating yourself is a legitimate thing to do in a conversation.
    job_id, duplicate = job_queue.submit(
        client, model, history, sys_prompt, on_done=on_done, setup=_inbox_setup,
        key=f"ingest:{Path(inbox_file).name}" if inbox_file else None)
    if duplicate:
        log.info("Chat send: already ingesting %s as job %s — not queueing again",
                 inbox_file, job_id)
    return {"job_id": job_id, "duplicate": duplicate}


def _link_raw_source_to_wiki(raw_path, inbox_url: str) -> None:
    """
    After archiving a raw file, find the matching wiki/sources/ page and stamp
    raw_source: into its frontmatter so wiki_page() can link to it directly.

    Matching strategy (in order):
      1. wiki/sources/ page whose raw_source: already matches — already done, return early
      2. wiki/sources/ page whose url: frontmatter matches inbox_url (exact)
      3. wiki/sources/ page whose slug matches the raw filename stem exactly
         e.g. raw/wirecutter-2026-shredders.html → sources/wirecutter-2026-shredders.md
    """
    import json as _json

    wiki_sources = WIKI_DIR / "sources"
    if not wiki_sources.is_dir():
        return

    raw_rel = str(raw_path.relative_to(REPO_ROOT))
    raw_stem = raw_path.stem  # filename without extension
    best = None

    for wf in wiki_sources.glob("*.md"):
        if wf.name == "index.md":
            continue
        try:
            wtext = wf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        wmeta, _ = _parse_frontmatter(wtext)
        if wmeta.get("raw_source"):
            if wmeta["raw_source"] == raw_rel:
                return  # already stamped correctly
            continue    # already linked to something else
        if inbox_url and wmeta.get("url", "").strip() == inbox_url:
            best = wf
            break
        if wf.stem == raw_stem:
            best = wf
            break

    if best is None:
        log.warning("_link_raw_source_to_wiki: no wiki/sources/ page found for %s", raw_path.name)
        return

    try:
        wtext = best.read_text(encoding="utf-8", errors="replace")
        wmeta, wbody = _parse_frontmatter(wtext)
        wmeta["raw_source"] = raw_rel
        fm_lines = ["---"]
        for k, v in wmeta.items():
            if isinstance(v, list):
                fm_lines.append(f"{k}: {_json.dumps(v)}")
            elif isinstance(v, bool):
                fm_lines.append(f"{k}: {'true' if v else 'false'}")
            else:
                sv = str(v)
                fm_lines.append(f"{k}: {_json.dumps(sv) if (chr(34) in sv or ':' in sv) else sv}")
        fm_lines.append("---")
        _atomic_write(best, "\n".join(fm_lines) + "\n" + wbody)
        log.info("Stamped raw_source=%s into %s", raw_rel, best.name)

        # Also stamp wiki_page back onto the raw file's frontmatter
        wiki_page_rel = str(best.relative_to(WIKI_DIR))
        try:
            raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
            raw_fm, raw_body = _parse_frontmatter(raw_text)
            raw_fm["wiki_page"] = wiki_page_rel
            raw_fm_lines = ["---"]
            for k, v in raw_fm.items():
                if isinstance(v, list):
                    raw_fm_lines.append(f"{k}: {_json.dumps(v)}")
                elif isinstance(v, bool):
                    raw_fm_lines.append(f"{k}: {'true' if v else 'false'}")
                else:
                    sv = str(v)
                    raw_fm_lines.append(f"{k}: {_json.dumps(sv) if (chr(34) in sv or ':' in sv) else sv}")
            raw_fm_lines.append("---")
            raw_path.write_text("\n".join(raw_fm_lines) + "\n" + raw_body, encoding="utf-8", errors="replace")
            log.info("Stamped wiki_page=%s into %s", wiki_page_rel, raw_path.name)
        except Exception as e2:
            log.warning("Failed to stamp wiki_page into raw file %s: %s", raw_path.name, e2)
    except Exception as e:
        log.error("_link_raw_source_to_wiki failed for %s: %s", raw_path.name, e)



def _mark_inbox_wikified(filename: str) -> None:
    """Mark a raw file as wikified in its frontmatter. Safe to call from any thread."""
    import json as _json
    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        log.warning("_mark_inbox_wikified: invalid path %s", filename)
        return
    if not p.exists():
        log.warning("_mark_inbox_wikified: file not found %s", filename)
        return
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
        fm, body = _parse_frontmatter(text)
        if fm.get("wikified"):
            return  # already marked
        fm["wikified"] = True
        fm["wikified_date"] = datetime.date.today().isoformat()
        fm_lines = ["---"]
        for k, v in fm.items():
            if isinstance(v, list):
                fm_lines.append(f"{k}: {_json.dumps(v)}")
            elif isinstance(v, bool):
                fm_lines.append(f"{k}: {'true' if v else 'false'}")
            else:
                sv = str(v)
                fm_lines.append(f"{k}: {_json.dumps(sv) if (chr(34) in sv or ':' in sv) else sv}")
        fm_lines.append("---")
        p.write_text("\n".join(fm_lines) + "\n" + body, encoding="utf-8", errors="replace")
        log.info("Marked wikified: %s", filename)
        _link_raw_source_to_wiki(p, fm.get("url", "").strip())
        # Repair first, index once, then validate. There used to be a _rebuild_index() here
        # as well, but the two passes below both modify pages, so that index was stale
        # before it finished being written and the rebuild after them could never be
        # skipped — two full rebuilds, seconds apart, on every wikify. Nothing between here
        # and the rebuild below reads the index; _validate_ingest, which does, runs after.
        result = _fix_wiki_links({})
        log.info("fix_wiki_links: %s", result)
        # Heal before validating, so the report reflects what is actually left wrong
        # rather than re-flagging defects the system already knows how to fix.
        # Scoped to what this ingest wrote. Measured at 13,000 pages the whole-wiki
        # sweep is 2.6s and validate is 7.3s, both run after EVERY article, while the
        # ingest touched ~20 pages — so ~11s of the server being busy was almost
        # entirely re-reading pages this ingest never looked at. The sweep still runs at
        # startup, so nothing stops being repaired; it stops being repaired 30× a day.
        _touched = agent_session_touched_pages()
        healed = heal_pages(only=_touched or None)
        if healed["pages"]:
            log.info("heal_pages: repaired %d page(s) — %d frontmatter field(s), %d reader URL(s)",
                     healed["pages"], healed["frontmatter"], healed["reader_urls"])
        result = _rebuild_index({})
        log.info("rebuild_index: %s", result)
        report = _validate_ingest({"paths": _touched} if _touched else {})
        log.info("validate_ingest:\n%s", report)
    except Exception as e:
        log.error("_mark_inbox_wikified failed for %s: %s", filename, e)


@app.route("/chat/stream/<job_id>")
@require_login
def chat_stream(job_id):
    def generate():
        yield from job_queue.tail(job_id)
    return Response(stream_with_context(generate()), mimetype="application/x-ndjson")


@app.route("/chat/events/<job_id>")
@require_login
def chat_events(job_id):
    """Non-streaming: return all events emitted by a job so far. For client-side polling."""
    f = job_queue._event_file(job_id)
    if not f.exists():
        return {"events": [], "done": False}
    events = []
    done = False
    try:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                events.append(ev)
                if ev.get("type") == "done":
                    done = True
            except json.JSONDecodeError:
                pass
    except OSError:
        pass
    return {"events": events, "done": done}


@app.route("/chat/status")
@require_login
def chat_status():
    return job_queue.status()


@app.route("/chat/clear", methods=["POST"])
@require_login
def chat_clear():
    clear_history()
    clear_display_log()
    return {"ok": True}


@app.route("/chat/cancel", methods=["POST"])
@require_login
def chat_cancel():
    data   = request.get_json(silent=True) or {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id:
        return {"error": "Missing job_id"}, 400
    found = job_queue.cancel(job_id)
    return {"ok": found}


@app.route("/queue")
@require_login
def queue_view():
    """The ingest queue: what is running, what is waiting, and how to change it.

    Asked for as *"maybe a way to view and manage the queue is needed"*. Until now the
    only thing that reported the queue at all was a count in the badge — and a count
    cannot say which article is in flight, which are behind it, or let you drop one
    without dropping all of them.

    Server-rendered and polled, deliberately: the reading list's in-flight columns are a
    VIEW of this queue, and the whole class of bug they just had came from the browser
    keeping its own idea of queue state. One answer, from the queue, on every page that
    shows it.
    """
    listing = job_queue.listing()

    def _article(key):
        """`ingest:<file>` → the article's title, so the page names things a human
        recognises rather than a 16-hex job id."""
        if not key or not key.startswith("ingest:"):
            return None
        name = key.split(":", 1)[1]
        raw = RAW_DIR / Path(name).name
        title = name
        if raw.is_file():
            try:
                fm, body = _parse_frontmatter(raw.read_text(encoding="utf-8",
                                                            errors="replace"))
                title = (fm.get("title") or "").strip() or name
            except Exception:
                pass
        return {"name": name, "title": title}

    running = None
    if listing["running"]:
        running = dict(listing["running"])
        running["article"] = _article(running.get("key"))
    waiting = []
    for w in listing["waiting"]:
        row = dict(w)
        row["article"] = _article(w.get("key"))
        waiting.append(row)

    return render_template("queue.html", running=running, waiting=waiting,
                           total=len(waiting) + (1 if running else 0))


@app.route("/chat/queue/drop", methods=["POST"])
@require_login
def chat_queue_drop():
    """Drop ONE waiting job. The running one is untouched — `/chat/cancel` is for that,
    and this is deliberately the safe action: nothing half-written is abandoned."""
    data = request.get_json(silent=True) or {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id:
        return {"error": "Missing job_id"}, 400
    found = job_queue.drop(job_id)
    if found:
        log.info("Queued job %s dropped by user", job_id)
    return {"ok": found, "pending": job_queue.status()["pending"]}


@app.route("/api/queue")
@require_login
def api_queue():
    """The same listing as JSON, for the page's poll."""
    listing = job_queue.listing()
    return {"running": listing["running"], "waiting": listing["waiting"],
            "pending": len(listing["waiting"])}


@app.route("/chat/queue/drain", methods=["POST"])
@require_login
def chat_queue_drain():
    """Drop every queued job; let the running one finish.

    The deploy workflow this exists for: queue a batch of wikifies, spot a bug, want the
    server on new code. Cancelling the running job abandons a half-written article;
    waiting for the whole queue can take hours. This stops the bleeding after the current
    one.
    """
    dropped = job_queue.drain()
    log.info("Queue drained by user: %d job(s) dropped", dropped)
    return {"ok": True, "dropped": dropped, "running": job_queue.status()["running"]}


# Enough that a normal search is complete in one go, capped so a one-letter query cannot
# serialize the whole wiki into a dropdown.
_SEARCH_RESULT_LIMIT = 50
_SEARCH_RESULT_MAX = 200


@app.route("/wiki/search")
@require_login
def wiki_search():
    q = request.args.get("q", "").strip()
    if not q or len(q) < 2:
        return {"results": []}
    res = search_wiki_core(q, WIKI_DIR)
    if res["error"]:
        return {"results": [], "total": 0}
    # The cap used to be a bare [:12] with nothing saying so, which reads as "the wiki
    # has 12 matches" rather than "you are seeing 12 of them". Return the real total so
    # the UI can say which it is, and raise the cap: the popup scrolls, and the arrow
    # keys make a longer list cheap to walk.
    hits = res["results"]
    limit = max(1, min(int(request.args.get("limit", _SEARCH_RESULT_LIMIT) or _SEARCH_RESULT_LIMIT),
                       _SEARCH_RESULT_MAX))
    return {
        "total": len(hits),
        "results": [
            {"path": str(r["path"].relative_to(WIKI_DIR)), "title": r["title"], "excerpt": r["snippet"]}
            for r in hits[:limit]
        ],
    }


@app.route("/wiki/")
@require_login
def wiki_home():
    return redirect(url_for("wiki_page", page_path="log.md"))


_LOG_PER_PAGE = 40


def _render_log_paginated(path: Path, page: int) -> "tuple[str, int, int]":
    """Render wiki/log.md one screenful of entries at a time.

    The log is append-only and unbounded — one entry per ingest, forever — and it is the
    Wiki tab's landing page, so the whole file was being read, converted to HTML and sent
    on every visit. Entries are prepended newest-first and each starts with an
    '## [date] operation | title' heading, which makes them cleanly splittable.

    Only the rendering is paged. The file itself stays a single complete audit trail.
    Returns (html, page, total_pages).
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)

    parts = re.split(r"(?m)^(?=##\s)", text)
    intro = parts[0] if parts and not parts[0].lstrip().startswith("##") else ""
    entries = [s for s in (parts[1:] if intro else parts) if s.strip()]

    total_pages = max(1, (len(entries) + _LOG_PER_PAGE - 1) // _LOG_PER_PAGE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * _LOG_PER_PAGE
    shown = entries[start:start + _LOG_PER_PAGE]

    body = (intro if page == 1 else "") + "".join(shown)
    body = _ensure_blank_line_before_lists(body)
    html = md_lib.markdown(body, extensions=_MD_EXTENSIONS)
    html = re.sub(r'href="([^"]*.md[^"]*)"',
                  lambda m: f'href="{_rewrite_md_link(m.group(1), path)}"', html)

    if total_pages > 1:
        nav = ['<div style="display:flex;gap:10px;align-items:center;margin:22px 0 6px;'
               'padding-top:14px;border-top:1px solid var(--border);font-size:14px;">']
        if page > 1:
            nav.append(f'<a href="/wiki/log.md?page={page - 1}">← Newer</a>')
        nav.append(f'<span style="color:var(--text2);">Page {page} of {total_pages} '
                   f'({len(entries)} entries)</span>')
        if page < total_pages:
            nav.append(f'<a href="/wiki/log.md?page={page + 1}" style="margin-left:auto;">Older →</a>')
        nav.append("</div>")
        html += "".join(nav)
    return html, page, total_pages


@app.route("/wiki/<path:page_path>")
@require_login
def wiki_page(page_path):
    p = WIKI_DIR / page_path
    if p.is_dir():
        p = p / "index.md"
    if not p.suffix:
        p = p.with_suffix(".md")
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    raw_text   = p.read_text(encoding="utf-8", errors="replace")
    meta, _    = _parse_frontmatter(raw_text)
    source_url = meta.get("url", "").strip() or None
    # For wiki/sources/ pages, check for a stamped raw_source field in frontmatter.
    raw_source_url = None
    # Check raw_source: field first, then fall back to sources: entries starting with raw/
    raw_source_url = None
    raw_source = meta.get("raw_source", "").strip()
    if raw_source and (REPO_ROOT / raw_source).exists():
        raw_source_url = "/" + raw_source
    else:
        for s in meta.get("sources", []):
            s = s.strip()
            if not s.startswith("raw/"):
                continue
            if (REPO_ROOT / s).exists():
                raw_source_url = "/" + s
                break
    wiki_rel = str(p.relative_to(WIKI_DIR))
    share_token = _share_token_for_path(wiki_rel)
    if wiki_rel == "log.md":
        try:
            _pg = int(request.args.get("page", 1))
        except ValueError:
            _pg = 1
        _content, _, _ = _render_log_paginated(p, _pg)
    else:
        _content = render_md(p)
    return render_template(
        "wiki.html",
        content=_content,
        title=page_display_title(raw_text, p.stem),
        sections=wiki_sections(),
        current_path=wiki_rel,
        # One rule, three doors: the agent tools, `wiki_save`, and now the button that
        # leads to it. A page the save route refuses must not offer an editor.
        immutable=immutable_page_reason(p),
        source_url=source_url,
        raw_source_url=raw_source_url,
        share_url=(url_for("share_page", token=share_token, _external=True) if share_token else None),
    )


@app.route("/wiki/<path:page_path>/edit")
@require_login
def wiki_edit(page_path):
    p = WIKI_DIR / page_path
    if p.is_dir():
        p = p / "index.md"
    if not p.suffix:
        p = p.with_suffix(".md")
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    # Refuse here, not only on save. Handing over a textarea for a page that cannot be
    # written invites the one thing this project keeps repairing — text typed into a box
    # and then lost — and the reason is the same one `wiki_save` gives.
    _why = immutable_page_reason(p)
    if _why:
        abort(403, description=_why)
    _raw = p.read_text(encoding="utf-8", errors="replace")
    return render_template(
        "wiki-edit.html",
        raw=_raw,
        title=page_display_title(_raw, p.stem),
        page_path=str(p.relative_to(WIKI_DIR)),
    )


@app.route("/api/wiki/<path:page_path>/save", methods=["POST"])
@require_login
def wiki_save(page_path):
    p = WIKI_DIR / page_path
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if not p.exists():
        return {"error": "Page not found"}, 404
    # The editor used to refuse only a path outside wiki/ and a page that was not there,
    # while the agent tools refused source pages and the generated ones — the same rule
    # described as an invariant, holding on one door and not the other. Asked to close it:
    # *"Close the holes. If I need to I have vim."* A shell on the box is a deliberate and
    # visible way round; an unguarded route is an accident waiting for the next client.
    _why = immutable_page_reason(p)
    if _why:
        return {"error": _why, "code": "IMMUTABLE"}, 400
    data = request.get_json(silent=True) or {}
    content = data.get("content")
    if content is None:
        return {"error": "No content"}, 400
    # Route through _atomic_write, not p.write_text(): it's the only thing that keeps
    # agent.py's in-memory title-map cache (used by the autolinker) honest. A manual
    # retitle through this editor that bypassed it would leave the cache pointing at the
    # old title until something unrelated happened to invalidate it, or the server restarted.
    begin_write_scope()   # this edit gets its own history revision, even on a reused thread
    with write_reason("user edit"):
        _atomic_write(p, content)
    # Autolink the result. The autolinker otherwise only ever runs over pages an ingest
    # touched, so prose written by hand here would keep its mentions as plain text
    # indefinitely — until some later ingest happened to touch this page for its own
    # reasons. Both writes fall in one history scope, so the editor's saved revision is
    # the page as it was before the edit, not the unlinked intermediate.
    try:
        rel = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
        log.info("wiki_save %s: %s", rel, _autolink({"path": f"wiki/{rel}"}))
    except (OSError, ValueError) as e:
        log.warning("wiki_save: autolink failed for %s: %s", page_path, e)
    return {"ok": True}


def _resolve_wiki_page_or_404(page_path: str) -> Path:
    p = WIKI_DIR / page_path
    if not p.suffix:
        p = p.with_suffix(".md")
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    return p


def _history_root() -> Path:
    """The history store's root, resolved now — see `_history_dir_for`."""
    import agent as _agent
    return _agent.HISTORY_DIR.resolve()


def _history_dir_for(p: Path) -> Path:
    """Where a page's revisions live.

    Reads `agent.HISTORY_DIR` at CALL time rather than the name this module imported,
    because `from agent import HISTORY_DIR` binds the VALUE — the captured-path trap
    `_mcp_path` is already commented for. It mattered little while this only built a URL;
    it decides a 404 now, so a stale base would report "no history" for a page that has
    some.
    """
    return _history_root() / p.resolve().relative_to(WIKI_DIR.resolve())


def _resolve_wiki_history_or_404(page_path: str) -> Path:
    """Like `_resolve_wiki_page_or_404`, but for a page that may have been DELETED.

    `merge_page` deletes the loser and snapshots its final content first, and
    `/api/mcp/curate/merge` hands back `/wiki/<loser>/history` as where that content
    lives. So the one page whose history is the only copy of anything is exactly the one
    with no file to resolve — and the resolver's `abort(404)` made the advertised URL a
    dead link, which turned "a merge is recoverable" into a claim the UI did not honour.

    The containment check is unchanged; what stands in for "the file exists" is "a
    history directory for it does", so a path with nothing recorded still 404s.
    """
    p = WIKI_DIR / page_path
    if not p.suffix:
        p = p.with_suffix(".md")
    try:
        p.resolve().relative_to(WIKI_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists() and not _history_dir_for(p).is_dir():
        abort(404)
    return p


def _history_page_text(p: Path) -> str:
    """The page's text, or its last recorded content once the page is gone.

    Only for titling the history view: `page_display_title` needs frontmatter, and a
    deleted page's is in its newest revision.
    """
    if p.is_file():
        return p.read_text(encoding="utf-8", errors="replace")
    d = _history_dir_for(p)
    revs = sorted(d.glob("*.md")) if d.is_dir() else []
    return revs[-1].read_text(encoding="utf-8", errors="replace") if revs else ""


# What the stamped reasons mean in the history view. Anything unrecognised falls back to
# the raw token with hyphens spaced out, so a new reason shows up readably without needing
# to be registered here first.
_REASON_LABELS = {
    "ingest": "ingest",
    "user edit": "your edit",
    "user-edit": "your edit",
    "revert": "revert",
    "relink": "relink sweep",
    "heal": "startup repair",
    "merge": "page merge",
    "rename-section": "section rename",
    "promote-opener": "opener added",
    "unlink-headings": "heading cleanup",
    "chat": "chat request",
}


@app.route("/wiki/<path:page_path>/history")
@require_login
def wiki_history(page_path):
    """List saved revisions of a page, newest first."""
    p = _resolve_wiki_history_or_404(page_path)
    # The source slug is stored; the human-readable title is not, so look it up. Cached
    # per request because a page's fifty revisions are usually a handful of sources.
    _src_titles: dict = {}

    def _source(slug):
        if not slug:
            return None
        if slug not in _src_titles:
            sp = WIKI_DIR / "sources" / f"{slug}.md"
            if not sp.is_file():
                # Revisions stamped while the slug was truncated at 72 characters name no
                # file, and there are already plenty of those on disk. A unique source page
                # whose name starts with what was stored is that page — resolve it rather
                # than dropping the link, so the rows written before the cap was raised
                # keep working. Ambiguous prefixes resolve to nothing, on purpose.
                _hits = [f for f in (WIKI_DIR / "sources").glob(f"{slug}*.md")]
                sp = _hits[0] if len(_hits) == 1 else sp
            _src_titles[slug] = (
                {"title": page_display_title(
                     sp.read_text(encoding="utf-8", errors="replace"), sp.stem),
                 "path": f"sources/{sp.stem}.md"}
                if sp.is_file() else
                # The source page was renamed or deleted. Say the slug rather than
                # nothing: it is still the best available answer to "which article".
                {"title": slug.replace("-", " "), "path": None})
        return _src_titles[slug]

    revs = [dict(r, why=_REASON_LABELS.get(r["why"],
                                           r["why"].replace("-", " ") if r["why"] else ""),
                 source=_source(r.get("source")))
            for r in page_history(p)]
    return render_template("wiki-history.html",
                           title=page_display_title(_history_page_text(p), p.stem),
                           current_path=str(p.relative_to(WIKI_DIR)),
                           deleted=not p.is_file(),
                           revisions=revs)


@app.route("/wiki/<path:page_path>/history/<rev>")
@require_login
def wiki_history_diff(page_path, rev):
    """Unified diff from one saved revision to the page as it stands now."""
    p = _resolve_wiki_history_or_404(page_path)
    f = _history_dir_for(p) / f"{rev}.md"
    try:
        f.resolve().relative_to(_history_root())   # no path traversal via rev
    except ValueError:
        abort(404)
    if not f.exists():
        abort(404)
    old = f.read_text(encoding="utf-8", errors="replace")
    # A deleted page diffs against nothing, which is the honest answer: every line removed.
    new = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""
    diff = list(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                     fromfile=f"{rev} (saved)", tofile="current", lineterm=""))
    # ?view=full renders the saved version as a page instead of as a diff. A diff answers
    # "what changed"; it does not answer "is the old one better", which is the question when
    # a rewrite has restructured everything and every line reads as changed. old_text was
    # already being passed to the template and nothing rendered it.
    view = "full" if request.args.get("view") == "full" else "diff"
    return render_template("wiki-history.html",
                           title=page_display_title(_history_page_text(p), p.stem),
                           current_path=str(p.relative_to(WIKI_DIR)),
                           deleted=not p.is_file(),
                           revisions=None, rev=rev, diff=diff, old_text=old,
                           view=view, old_html=render_md_text(old, p),
                           identical=(old == new))


@app.route("/api/wiki/<path:page_path>/preview")
@require_login
def wiki_preview(page_path):
    """Title, type, blurb and section names for one page — what a hover card shows.

    Read-only and deliberately cheap: one file read, no markdown rendering, no link
    rewriting. The blurb comes from agent.first_desc_line, the same function that writes
    the wiki index, so the index entry for a page and the card you get hovering a link to
    it cannot say different things.
    """
    p = _resolve_wiki_page_or_404(page_path)
    text = p.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_frontmatter(text)
    names = [n for _lvl, n in _page_section_names(body, meta.get("title", ""))]
    return {
        "title":    page_display_title(text, p.stem),
        "type":     str(meta.get("type", "")).strip(),
        "snippet":  first_desc_line(text),
        "sections": names,
        "url":      "/wiki/" + str(p.relative_to(WIKI_DIR)).replace("\\", "/")[:-3],
    }


@app.route("/api/wiki/<path:page_path>/revert/<rev>", methods=["POST"])
@require_login
def wiki_revert(page_path, rev):
    """Restore a saved revision. The current content is snapshotted first by
    _atomic_write, so a revert is itself revertible.

    It restores a DELETED page too, which is the point of letting the history view
    resolve one: undoing a merge that carried the wrong lines is exactly the recovery
    `_snapshot_version` exists for, and `_atomic_write` recreates the file through the
    same chokepoint — inheriting the directory's ownership — as any other write.
    """
    p = _resolve_wiki_history_or_404(page_path)
    f = _history_dir_for(p) / f"{rev}.md"
    try:
        f.resolve().relative_to(_history_root())
    except ValueError:
        return {"error": "Invalid revision"}, 400
    if not f.exists():
        return {"error": "Revision not found"}, 404
    with write_reason("revert"):
        _atomic_write(p, f.read_text(encoding="utf-8", errors="replace"))
    log.info("Reverted %s to revision %s", p.relative_to(WIKI_DIR), rev)
    return {"ok": True}


@app.route("/api/wiki/<path:page_path>/share", methods=["POST"])
@require_login
def wiki_share(page_path):
    p = _resolve_wiki_page_or_404(page_path)
    wiki_rel = str(p.relative_to(WIKI_DIR))
    token = _share_token_for_path(wiki_rel)
    if not token:
        tokens = _load_share_tokens()
        token = secrets.token_urlsafe(20)
        tokens[token] = {"path": wiki_rel, "created": datetime.datetime.now().isoformat(timespec="seconds")}
        _save_share_tokens(tokens)
        log.info("Share link created for %s", wiki_rel)
    return {"ok": True, "url": url_for("share_page", token=token, _external=True)}


@app.route("/api/wiki/<path:page_path>/unshare", methods=["POST"])
@require_login
def wiki_unshare(page_path):
    p = _resolve_wiki_page_or_404(page_path)
    wiki_rel = str(p.relative_to(WIKI_DIR))
    tokens = _load_share_tokens()
    remaining = {t: e for t, e in tokens.items() if e.get("path") != wiki_rel}
    if len(remaining) != len(tokens):
        _save_share_tokens(remaining)
        log.info("Share link revoked for %s", wiki_rel)
    return {"ok": True}


@app.route("/api/wiki/<path:page_path>/text")
@require_login
def wiki_plaintext(page_path):
    """Plain-text version of a page for copy/paste (email, Notes, anywhere that isn't
    rendering markdown) — no login bypass, no persistent state, just a conversion."""
    p = _resolve_wiki_page_or_404(page_path)
    return {"ok": True, "title": p.stem.replace("-", " ").title(), "text": render_md_plaintext(p)}


@app.route("/share/<token>")
def share_page(token):
    """Public, unauthenticated view of one explicitly-shared page. No login, no nav back
    into the wiki, no internal links — see render_md_shareable for what's stripped."""
    entry = _load_share_tokens().get(token)
    if not entry:
        abort(404)
    p = WIKI_DIR / entry["path"]
    if not p.exists():
        abort(404)
    _raw = p.read_text(encoding="utf-8", errors="replace")
    meta, _ = _parse_frontmatter(_raw)
    return render_template(
        "share.html",
        title=page_display_title(_raw, p.stem),
        content=render_md_shareable(p),
        source_url=meta.get("url", "").strip() or None,
    )


@app.route("/wiki/lint")
@require_login
def wiki_lint():
    import re as _re
    SKIP_ALL   = {"log.md"}
    SKIP_FM    = {"index.md", "overview.md", "reading-list.md"}
    required_fields = {"title", "type", "tags", "created", "updated", "sources"}
    index_text = (WIKI_DIR / "index.md").read_text(encoding="utf-8") if (WIKI_DIR / "index.md").exists() else ""

    broken_links, missing_fm, not_indexed = [], [], []
    for f in wiki_pages():
        if f.name in SKIP_ALL:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(f.relative_to(WIKI_DIR))

        if f.name not in SKIP_FM:
            fm_match = _re.match(r"^---\s*\n(.*?)\n---", text, _re.DOTALL)
            if fm_match:
                fm_keys = {l.split(":", 1)[0].strip() for l in fm_match.group(1).splitlines() if ":" in l}
                missing = required_fields - fm_keys
                if missing:
                    missing_fm.append({"file": rel, "missing": ", ".join(sorted(missing))})
            else:
                missing_fm.append({"file": rel, "missing": "no frontmatter"})

        # Any absolute URI (scheme prefix — http:, mailto:, about:, chrome:, ...) is not a
        # relative wiki path; only report links that look wiki-internal and don't resolve.
        for link_text, link_path in _re.findall(r'\[([^\]]+)\]\(([^)]+)\)', text):
            if link_path.startswith("#") or _re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", link_path):
                continue
            target = (f.parent / link_path).resolve()
            if not target.exists():
                broken_links.append({"file": rel, "link": link_path, "text": link_text})

        if f.name not in SKIP_FM and f.parent != WIKI_DIR and rel not in index_text:
            not_indexed.append(rel)

    return render_template("wiki-lint.html",
                           broken_links=broken_links,
                           missing_fm=missing_fm,
                           not_indexed=not_indexed)


@app.route("/wiki/tags")
@require_login
def wiki_tags():
    import re as _re
    from collections import defaultdict
    tag_map = defaultdict(list)  # tag -> list of {title, path, type}
    for f in wiki_pages():
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = _re.match(r"^---\s*\n(.*?)\n---", text, _re.DOTALL)
        if not fm:
            continue
        meta = {}
        for line in fm.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        tags_raw = meta.get("tags", "")
        # Canonical via agent.parse_tags_line: a tag wrapped in backticks used to read as
        # a tag of its own here, so one subject's tag page split in two.
        tags = parse_tags_line(tags_raw)
        title = meta.get("title", "").strip('"')
        pg_type = meta.get("type", "").strip()
        rel = str(f.relative_to(WIKI_DIR))
        for tag in tags:
            if tag and tag not in ("index", "meta"):
                tag_map[tag].append({"title": title, "path": rel, "type": pg_type})
    tags_sorted = sorted(tag_map.items(), key=lambda x: (-len(x[1]), x[0]))
    return render_template("wiki-tags.html", tags=tags_sorted, sections=wiki_sections(), current_path="tags")


@app.route("/wiki/tags/<tag>")
@require_login
def wiki_tag(tag):
    import re as _re
    pages = []
    for f in wiki_pages():
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = _re.match(r"^---\s*\n(.*?)\n---", text, _re.DOTALL)
        if not fm:
            continue
        meta = {}
        for line in fm.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        tags_raw = meta.get("tags", "")
        # Canonical via agent.parse_tags_line: a tag wrapped in backticks used to read as
        # a tag of its own here, so one subject's tag page split in two.
        tags = parse_tags_line(tags_raw)
        if tag not in tags:
            continue
        title = meta.get("title", "").strip('"')
        pg_type = meta.get("type", "").strip()
        updated = meta.get("updated", "").strip()
        rel = str(f.relative_to(WIKI_DIR))
        # Grab first non-heading, non-empty line of body as summary
        body = text[fm.end():]
        summary = next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith("#")), "")
        pages.append({"title": title, "path": rel, "type": pg_type, "updated": updated, "summary": summary})
    pages.sort(key=lambda x: x["title"].lower())
    return render_template("wiki-tag.html", tag=tag, pages=pages, sections=wiki_sections(), current_path="tags")


# Wiki-wide relink. Runs in a daemon thread rather than the request: cost per page grows
# with the number of titles, so the sweep is quadratic in wiki size and takes minutes to
# an hour. State lives here so progress survives navigating away and back.
_relink_state = {"running": False, "scanned": 0, "total": 0, "changed": 0,
                 "current": "", "finished_at": "", "elapsed": 0.0, "error": ""}
_relink_lock = threading.Lock()
_relink_stop = threading.Event()


@app.route("/wiki/relink", methods=["POST"])
@require_login
def wiki_relink_start():
    with _relink_lock:
        if _relink_state["running"]:
            return {"ok": False, "error": "Already running"}, 409
        _relink_state.update(running=True, scanned=0, total=0, changed=0,
                             current="", finished_at="", elapsed=0.0, error="")
    _relink_stop.clear()

    def _run():
        def _progress(done, total, path, changed):
            with _relink_lock:
                _relink_state.update(scanned=done, total=total, current=path, changed=changed)
        try:
            res = relink_all(progress=_progress, should_stop=_relink_stop.is_set)
            with _relink_lock:
                _relink_state.update(changed=res["changed"], elapsed=res["elapsed"])
        except Exception as e:                      # never leave the UI stuck on "running"
            log.exception("relink_all failed")
            with _relink_lock:
                _relink_state["error"] = str(e)
        finally:
            with _relink_lock:
                _relink_state.update(
                    running=False, current="",
                    finished_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))

    threading.Thread(target=_run, daemon=True, name="relink-all").start()
    return {"ok": True}


@app.route("/wiki/relink/status")
@require_login
def wiki_relink_status():
    with _relink_lock:
        return dict(_relink_state)


@app.route("/wiki/relink/stop", methods=["POST"])
@require_login
def wiki_relink_stop():
    _relink_stop.set()
    return {"ok": True}


@app.route("/wiki/fix-broken-links", methods=["POST"])
@require_login
def wiki_fix_broken_links():
    import re as _re
    SKIP = {"log.md"}
    total_fixed = 0
    pages_fixed = 0

    def _check(m, page_path):
        text, target_str = m.group(1), m.group(2)
        if target_str.startswith(("http", "#", "mailto")):
            return m.group(0)
        resolved = (page_path.parent / target_str).resolve()
        if resolved.exists():
            return m.group(0)
        return text

    for f in wiki_pages():
        if f.name in SKIP:
            continue
        try:
            original = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fixed = _re.sub(r'\[([^\]]+)\]\(([^)]+)\)', lambda m: _check(m, f), original)
        if fixed != original:
            # _atomic_write, not write_text: it is the chokepoint that records a version
            # snapshot and keeps the title-map cache honest.
            _atomic_write(f, fixed)
            total_fixed += original.count("[") - fixed.count("[")
            pages_fixed += 1

    return redirect(url_for("wiki_lint"))


@app.route("/raw/")
@app.route("/raw")
@require_login
def raw_index():
    from flask import redirect
    index = RAW_DIR / "index.md"
    if not index.exists():
        _rebuild_index({})
    return render_template("wiki.html",
               title="Raw Sources",
               content=render_md(index),
               current_path="",
               sections=wiki_sections(),
               source_url=None,
               raw_source_url=None)


@app.route("/raw/<path:filename>")
@require_login
def raw_file(filename):
    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    if p.is_dir():
        abort(404)

    # Serve as plain text or HTML depending on file type
    if p.suffix in ('.md', '.txt', '.url'):
        content = p.read_text(encoding='utf-8', errors='replace')
        return render_template(
            "raw.html",
            title=page_display_title(content, p.stem),
            content=content if p.suffix == '.txt' else render_md_raw(content),
            filename=filename,
        )
    else:
        # For other files, serve as download
        return send_file(p, as_attachment=True)


@app.route("/reading-list")
@app.route("/inbox")
@require_login
def inbox():
    push_key    = cfg_get("api", "push_key", "")
    base_url    = cfg_get("server", "base_url", "http://localhost:8080").rstrip("/")
    show_archived = request.args.get("archived") == "1"
    return render_template("inbox.html", items=list_inbox(show_archived=show_archived),
                           show_archived=show_archived,
                           push_key=push_key, base_url=base_url)


@app.route("/inbox/log")
@require_login
def inbox_log():
    """Render inbox processing history (full agent turns) in the chat UI."""
    try:
        messages = json.loads(INBOX_LOG_FILE.read_text(encoding="utf-8")) if INBOX_LOG_FILE.exists() else []
    except Exception:
        messages = []
    display = [
        {"role": m["role"], "content": m.get("content", "")}
        for m in messages
        if m["role"] in ("user", "assistant") and m.get("content")
    ]
    return render_template("chat.html", history=display)


@app.route("/inbox/list")
@require_login
def inbox_list():
    """API endpoint that returns inbox items as JSON for polling/auto-refresh."""
    items = list_inbox()
    return {"items": items}


@app.route("/inbox/search")
@require_login
def inbox_search():
    q = request.args.get("q", "").strip()
    show_archived = request.args.get("archived", "0") == "1"
    if len(q) < 2:
        return {"results": []}
    words = [w.lower() for w in q.split() if w]
    results = []
    for f in RAW_DIR.iterdir():
        if not f.is_file() or f.name.startswith(".") or f.name == "index.md":
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm, body = _parse_frontmatter(text)
        is_archived = bool(fm.get("archived"))
        if is_archived != show_archived:
            continue
        text_lower = text.lower()
        if not all(w in text_lower for w in words):
            continue
        title = fm.get("title", "").strip() or f.stem
        excerpt = ""
        for line in body.splitlines():
            if line.strip() and any(w in line.lower() for w in words):
                excerpt = line.strip()[:120]
                break
        results.append({"name": f.name, "title": title, "excerpt": excerpt})
    return {"results": results}


# ---------------------------------------------------------------------------
# External API — /api/*
# ---------------------------------------------------------------------------

def _api_key(key_name: str) -> str:
    """The configured value of one API key — the single place that decides where it lives.

    Two stores, one precedence, because they answer different questions. `config.json` is
    the deploy-time default, edited by hand on the server; `wiki/.user.json` is what the
    settings page writes when somebody clicks Generate. **The settings page wins**, since
    a click that does not take effect is worse than a config file that is quietly shadowed,
    and `/settings` shows which store a live key came from.

    `.user.json` rather than `config.json` deliberately: the settings page already owns
    that file and the server already writes it safely, while `config.json` holds the LLM
    api_key and the admin password. Teaching the web app to rewrite THAT file to store a
    key is a bug one typo away from destroying the provider credentials, and the feature
    does not need it.

    **A key PRESENT in settings is authoritative even when empty**, which is what makes
    Revoke work: `config.json` may hold a key this server is no longer meant to accept, so
    an empty settings entry has to mean "revoked" and not "fall through to the default".
    `None` is absent; `""` is revoked.
    """
    try:
        settings = get_settings() or {}
    except Exception:                      # a damaged .user.json must not open the door
        settings = {}
    val = settings.get(f"api_{key_name}")
    if val is not None:
        return str(val).strip()
    return cfg_get("api", key_name, "").strip()


#: Which credentials satisfy a route's requirement. **The curation key is a strict
#: SUPERSET of the write key, and this is what makes that true rather than accidental.**
#:
#: Found by being asked *"how do i add both keys, or is it dumb that you made 2 keys for
#: levels?"* — and the answer to the first half is that you cannot: a connector carries
#: one header, so one key. The honest advice is therefore "present the curation key and
#: you get everything", which sent me to check what happens when that is the ONLY key
#: generated. Measured: `tools/list` advertised all eight tools and the five write-tier
#: ones answered `501 NOT_CONFIGURED` for ever, because `/api/mcp/write` and its siblings
#: check `mcp_key` by name. That is exactly the failure this file has a rule against — a
#: tool that always refuses costs the model a call and the refusal names no move it can
#: make — and it sits on the most likely path a reader of that advice takes.
#:
#: `push_key` is deliberately absent: it rides on a phone and in a browser bookmark and
#: can only add a reading-list item, so nothing should widen it, and the whole point of
#: separate secrets is that revoking one does not depend on another.
_KEY_SUPERSETS = {"mcp_key": ("mcp_key", "curate_key"),
                  # `lookup_key` is the NARROWEST read credential: it reports which
                  # pages a text mentions, with one descriptive line each, and no
                  # page body at all. It is widened by the two keys that can already
                  # read every page, because refusing them would be a route that
                  # answers 501 to a credential strictly more powerful than the one
                  # it wants — the advertised-but-always-refusing failure above.
                  "lookup_key": ("lookup_key", "mcp_key", "curate_key")}


def _api_auth(key_name: str = "push_key"):
    """
    Validate Bearer token for external API routes.
    Returns (True, None) on success, or (False, (body, status)) on failure.

    **`key_name` exists so the two APIs do not share a secret, not so there are two
    implementations.** `push_key` is carried by the iOS Shortcut and the bookmarklet, so
    it lives on a phone and in a browser bookmark and can only add a reading-list item.
    `mcp_key` reaches `/api/mcp/*`, which reads any page in the wiki and will write to
    them — a different blast radius, so a different key, and revoking one must not break
    the other. Everything that makes this safe is here once: it FAILS CLOSED when no key
    is set rather than letting `"" == ""` authenticate everyone, and it compares with
    `hmac.compare_digest`, because a plain `!=` leaks the key one character at a time to
    anyone who can measure the reply and these routes need no login.
    """
    # Accept the key this route names, plus any credential defined as its superset. Fails
    # closed on the SET being empty rather than on one name: with only the curation key
    # generated, demanding `mcp_key` by name answered 501 for a tool that was advertised
    # and could have worked.
    accepted = [k for k in _KEY_SUPERSETS.get(key_name, (key_name,)) if _api_key(k)]
    if not accepted:
        return False, ({"error": f"API not configured — generate a key on /settings, or "
                                 f"set api.{key_name} in config.json",
                        "code": "NOT_CONFIGURED"}, 501)
    auth = request.headers.get("Authorization", "").strip()
    if not auth.startswith("Bearer "):
        return False, ({"error": "Authorization header required: Bearer <token>",
                        "code": "UNAUTHORIZED"}, 401)
    tok = auth[7:].strip()
    # Every candidate is compared, and with compare_digest each time: returning early on
    # the first match would still be constant-time per comparison, but `any()` over a
    # generator would short-circuit and leak which key matched through timing. Summing the
    # results keeps the work the same whichever one it was.
    if not sum(hmac.compare_digest(tok, _api_key(k)) for k in accepted):
        return False, ({"error": "Invalid API key", "code": "FORBIDDEN"}, 403)
    return True, None


@app.route("/api/status")
def api_status():
    """
    Health check — no auth required.
    Returns whether the push API is configured and the API version.
    """
    return {
        "ok": True,
        "version": "1",
        # Through `_api_key`, not `cfg_get`: settings wins over config.json, so reading
        # config directly made status report the OPPOSITE of what `_api_auth` accepts
        # after a Generate or a Revoke on /settings.
        "push_configured": bool(_api_key("push_key")),
        "mcp_configured": bool(_api_key("mcp_key")),
        "curate_configured": bool(_api_key("curate_key")),
    }


# ---------------------------------------------------------------------------
# /api/mcp/* — the surface tools/mcp_server.py exposes to an MCP client
# ---------------------------------------------------------------------------
#
# **This is an HTTP client of the running server, deliberately, and not a second process
# editing the tree.** CLAUDE.md records that separating the ingest was deferred for one
# specific reason: it "turns a single-writer wiki into a two-writer one, which is exactly
# what the autolinker's cache invalidation assumes is not true — the mtime backstop would
# become load-bearing rather than a backstop". An MCP server touching `wiki/` directly is
# that same second writer. Going through these routes keeps serve.py the only writer, and
# every edit inherits `_atomic_write`, the history snapshot, the autolink and the
# ownership inheritance for nothing.
#
# It also happens to be the only design that WORKS: the wiki lives on the jail and the
# client does not, so a filesystem MCP server would reach an empty tree.

def _mcp_budget():
    """The caller's declared output budget, from the request.

    An MCP client's limits are its own and nothing here can infer them, so it says. The
    value is clamped in `set_output_budget_tokens` — a client is trusted to know its own
    budget, not to switch a guard off by claiming an absurd one.
    """
    raw = request.args.get("budget") or (request.get_json(silent=True) or {}).get("budget")
    return raw


def _mcp_path(path: str) -> "tuple[str, dict | None]":
    """Validate a wiki-relative path from an API caller.

    Containment is checked by RESOLVING, not by string inspection: `wiki/../etc/passwd`
    normalises away and a prefix test on the raw string passes it.
    """
    path = (path or "").strip().lstrip("/")
    if not path:
        return "", {"error": "path is required", "code": "BAD_PATH"}
    if not path.startswith("wiki/") or not path.endswith(".md"):
        return "", {"error": "path must be a wiki-relative .md file, e.g. "
                             "wiki/entities/donald-trump.md", "code": "BAD_PATH"}
    try:
        resolved = (REPO_ROOT / path).resolve()
        rel = resolved.relative_to(WIKI_DIR.resolve())
    except (ValueError, OSError):
        return "", {"error": "path escapes the wiki", "code": "BAD_PATH"}
    # A revision is a record, never a page. Tested against the path's own PARTS rather
    # than against HISTORY_DIR, because serve.py does `from agent import HISTORY_DIR`,
    # which binds the VALUE at import — the captured-path trap CLAUDE.md documents, and
    # the reason this check silently passed everything under a rebound wiki.
    if ".history" in rel.parts:
        return "", {"error": "the history store is a record, not a page", "code": "BAD_PATH"}
    # Hand back the NORMALISED path, not the string that was validated. They differ for
    # anything carrying `.` or `..` — `wiki/entities/../entities/x.md` is contained and so
    # passes, and every caller then resolves it again for itself. One of them resolving it
    # differently is how a check that passed and a write that landed stop describing the
    # same file; returning the resolved form means the check and the write cannot disagree.
    return f"wiki/{rel.as_posix()}", None


@app.route("/api/mcp/read")
def api_mcp_read():
    """Read a page, or one section of it, exactly as the agent tools do.

    Same guards, same outline-above-the-limit behaviour, same read-coverage bookkeeping —
    this is `_read_file`/`_read_section` and not a reimplementation, because a second
    reader is a second answer about what a page contains.

    `init_session()` per request is deliberate. These threads are reused, so without it a
    read would inherit whatever read coverage and refusal counters the previous request
    left on the thread, and `update_section`'s read-before-write guard would pass on a
    page this caller has never seen.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    path, perr = _mcp_path(request.args.get("path", ""))
    if perr:
        return perr, 400
    section = (request.args.get("section") or "").strip()
    try:
        offset = int(request.args.get("offset", -1))
    except (TypeError, ValueError):
        offset = -1
    init_session()
    with output_budget(_mcp_budget()):
        if section:
            body = _read_section({"path": path, "section": section})
        else:
            body = _read_file(path, offset)
        if not isinstance(body, str):
            return {"error": "that page is an image or a PDF, not markdown",
                    "code": "NOT_TEXT"}, 415
        return {"ok": True, "path": path, "section": section,
                "budget_tokens": output_budget_tokens(), "content": body}


def _mcp_write_target(raw_path: str):
    """Resolve and authorise a page for an MCP write. Returns (Path, error_or_None)."""
    path, perr = _mcp_path(raw_path)
    if perr:
        return None, (perr, 400)
    p = REPO_ROOT / path
    if not p.is_file():
        return None, ({"error": f"no page at {path}", "code": "NOT_FOUND"}, 404)
    why = immutable_page_reason(p)
    if why:
        return None, ({"error": why, "code": "IMMUTABLE"}, 400)
    return p, None


@app.route("/api/mcp/write", methods=["POST"])
def api_mcp_write():
    """Replace a whole page — the editor's own shape, for a caller holding `mcp_key`.

    Deliberately `wiki_save`'s behaviour rather than `update_file`'s: one get, one write,
    `_atomic_write` for the history snapshot and the ownership inheritance, then the
    autolink. The accretion guards are not applied here and `_truncation_refusal` is, for
    the reasons at the top of this block.

    `begin_write_scope()` and the `write_reason` are what put this in page history as one
    revision labelled for what it was, so `/wiki/<path>/history` can tell an MCP rewrite
    from an ingest and from a hand edit — and revert either.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    p, err = _mcp_write_target(data.get("path", ""))
    if err:
        return err
    content = data.get("content")
    if not isinstance(content, str):
        return {"error": "content must be a string", "code": "BAD_CONTENT"}, 400

    budget_tokens = _mcp_budget()
    with output_budget(budget_tokens):
        budget_chars = output_budget_tokens() * 4
        old = p.read_text(encoding="utf-8", errors="replace")
        why = _truncation_refusal(old, content, budget_chars,
                                  bool(data.get("acknowledge_shrink")))
        if why:
            return {"error": f"refused — {why}", "code": "TRUNCATION"}, 409
        rel = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
        begin_write_scope()
        with write_reason("mcp-rewrite"):
            _atomic_write(p, content)
        # The page is saved at this point — history snapshot taken, ownership inherited —
        # so the link pass is moved off the request rather than being allowed to decide
        # whether this write is reported as having happened. A linking failure was already
        # non-fatal here; now it is also non-blocking. See agent.deferred_autolink().
        _spawn_autolink(rel, "mcp-rewrite")
        log.info("api_mcp_write %s: %d -> %d chars; linking deferred",
                 rel, len(old), len(content))
        return {"ok": True, "path": f"wiki/{rel}", "bytes": len(content),
                "autolink": "running in the background",
                "revert": f"/wiki/{rel}/history"}


@app.route("/api/mcp/replace", methods=["POST"])
def api_mcp_replace():
    """Replace one exactly-quoted passage — `replace_text`, over HTTP.

    **The tool to reach for on a large page, and the closest thing here to what a person
    actually does in the editor:** you do not retype a page to change a paragraph. It is
    also the answer to the one asymmetry a whole-page route cannot fix — a browser posts
    back bytes it is already holding, while a client has to emit every byte it writes, so
    on a 223KB page a splice is the difference between a few hundred characters and
    fifty-six thousand tokens of regeneration.

    `agent._replace_text` is shared rather than reimplemented, so its uniqueness contract
    holds identically on both doors: a quote matching nothing, or matching twice, is
    refused rather than guessed at.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    p, err = _mcp_write_target(data.get("path", ""))
    if err:
        return err
    old_text, new_text = data.get("old_text"), data.get("new_text")
    if not isinstance(old_text, str) or not old_text:
        return {"error": "old_text must be a non-empty string quoted from the page",
                "code": "BAD_ARGS"}, 400
    if not isinstance(new_text, str):
        return {"error": 'new_text must be a string ("" to delete the passage)',
                "code": "BAD_ARGS"}, 400
    rel = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
    init_session()
    # deferred_autolink(): _replace_text writes with _atomic_write and THEN links, so the
    # edit is durable before this scope exits — on a 500KB page the link pass alone ran
    # past nginx's patience and the client was told the outcome was unknown for work that
    # had succeeded. The scope survives init_session() above because it is not on _tl.
    with deferred_autolink() as _queued:
        with output_budget(_mcp_budget()):
            begin_write_scope()
            with write_reason("mcp-edit"):
                res = _replace_text({"path": f"wiki/{rel}", "old_text": old_text,
                                     "new_text": new_text})
    # The tool answers in prose for the model and starts refusals with "Error:", which is
    # the one thing that distinguishes a refusal from a success in its reply.
    if isinstance(res, str) and res.lstrip().startswith("Error:"):
        return {"error": res, "code": "REFUSED"}, 409
    log.info("api_mcp_replace %s: %d -> %d chars; linking %s", rel, len(old_text),
             len(new_text), "deferred" if _queued else "not needed")
    return {"ok": True, "path": f"wiki/{rel}", "result": res,
            "autolink": "running in the background" if _queued else "not needed",
            "revert": f"/wiki/{rel}/history"}


# ---------------------------------------------------------------------------
# /api/mcp/curate/* — the third tier: whole-wiki edits and page deletion
# ---------------------------------------------------------------------------
#
# Asked for as *"There are a couple command line tools like merge pages and rename. Can
# those be added as a higher level mcp options? Like new priv level. My store is kind of a
# mess, and I'd like you to help clean it."*
#
# **A separate key, because the blast radius differs by orders of magnitude.** Everything
# in the write tier touches ONE page and is revertable from that page's history. These two
# do not:
#
#   rename_page   rewrites every inbound link across the whole wiki — hundreds of pages in
#                 one call, plus a file move and a history move
#   merge_page    DELETES a page. It is the only destructive operation in the system
#
# Revoking the ability to delete pages without also revoking the ability to fix a
# paragraph is a distinction worth a key, and `_api_key` already serves any number of them.
#
# **The budget is still not an authorization parameter here**, for the reason recorded on
# the write tier: it is self-declared, so if anything scaled with it a client would
# escalate by claiming a bigger number. These routes do not read it at all.

def _curate_auth():
    """`curate_key` OR `mcp_key` — deliberately NOT a fallback to `push_key`.

    A caller holding the curate key can do everything the write tier can, so requiring
    both keys would be ceremony; a caller holding only the write key cannot reach here.
    `_api_key` is the one resolver, so Revoke on `/settings` works the same way for both.
    """
    ok, err = _api_auth("curate_key")
    if ok:
        return True, None
    # A missing curate key is 501 NOT_CONFIGURED, which is the honest answer — but if the
    # presented key IS the curate key's, the 403 above is final and must not be softened.
    return ok, err


@app.route("/api/mcp/cite", methods=["POST"])
def api_mcp_cite():
    """Add sources to a page's frontmatter without rewriting the page. Write tier.

    One page, revertable from its own history, so it sits with `write_page` rather than in
    the curate tier. It does NOT autolink — the body is untouched — which is what keeps it
    fast on a page whose whole-page write times out.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    rel, perr = _mcp_path(data.get("path", ""))
    if perr:
        return perr, 400
    srcs = data.get("sources")
    if isinstance(srcs, str):
        srcs = [srcs]
    if not isinstance(srcs, list) or not srcs:
        return {"error": "sources must be a non-empty list of wiki/sources/... paths",
                "code": "BAD_SOURCES"}, 400
    r = cite_sources(rel, srcs)
    return (r, 400) if r.get("error") else r


@app.route("/api/mcp/tag", methods=["POST"])
def api_mcp_tag():
    """Set or drop a utility tag on a page's frontmatter. Touches ONE page and is revertable
    from that page's own history, so the WRITE tier by this file's own test — the same
    place `cite_sources` sits, and for the same reason.

    Reported by a curation client that had finished the work and could not record it:
    *"6 pages still carry the _todo tag even though their text is clean… These six are too
    big for that, and the server can only change the tag through a whole-page rewrite."*
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    rel, perr = _mcp_path(data.get("path", ""))
    if perr:
        return perr, 400
    tag = data.get("tag") or _TODO_TAG
    if not isinstance(tag, str):
        return {"error": "tag must be a string", "code": "BAD_TAG"}, 400
    # A real boolean, never truthiness: `on: "false"` is a string and means the opposite of
    # what whoever sent it intended, and the direction decides whether a tag is added or
    # removed. Absent means clear, which is what this route did before it could set.
    on = data.get("on", False)
    if not isinstance(on, bool):
        return {"error": "on must be true (set the tag) or false (clear it)",
                "code": "BAD_ON"}, 400
    r = set_utility_tag(rel, tag, on=on)
    return (r, 400) if r.get("error") else r


@app.route("/api/mcp/which-source")
def api_mcp_which_source():
    """Which source a passage on a page came from. Read-only, so the base tier.

    Asked for by a curation client moving text between pages: *"for a few facts I moved, I
    couldn't tell which of the Trump page's 731 sources they came from… I'd rather tell you
    than guess which ones they are."* Guessing is what must not happen, so every answer
    carries `how` it was reached and "unknown" is a real answer.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    path = (request.args.get("path") or "").strip()
    passage = (request.args.get("passage") or "").strip()
    rel, perr = _mcp_path(path)
    if perr:
        return perr, 400
    if not passage:
        return {"error": "passage is required — quote one sentence from the page",
                "code": "BAD_PASSAGE"}, 400
    return which_source(rel, passage)


@app.route("/api/mcp/duplicates")
def api_mcp_duplicates():
    """Groups of pages that look like one subject — `find_duplicate_pages.py`'s answer.

    Read-only, so it sits behind the write key rather than the curate one: knowing which
    pages collide changes nothing, and it is the report you need before deciding whether a
    merge is right.

    **It lived at `/api/mcp/curate/duplicates` and was therefore DEAD**, which is worth
    keeping. `Client._key_for` picks the credential from the route PREFIX — deliberately,
    so a curation route added later cannot be authenticated with the lesser key — so a
    read-only report sitting under `/curate/` was sent `curate_key` and checked against
    `mcp_key`: a guaranteed 403 on every call, and it was only advertised when the curate
    key existed, so there was no configuration in which it worked. **A route's address IS
    its tier**; reasoning about a route's key separately from where I had put it is what
    produced a tool that could never succeed. Moving the URL makes the two agree rather
    than teaching the client an exception.

    The test missed it because it called the route with a hand-built `Authorization`
    header instead of going through `Client` — the same "testing the stub rather than the
    code" shape recorded twice already in this file.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    # **The cap was honest and the plural groups were still unreachable**, which is the
    # gap this answers. Reported by a cleanup client: *"it shows only the first 15 groups,
    # and the plural pairs sort after all the exact matches. Last time there were 145
    # groups in total, so the plural ones are all below the cutoff."* Correct — the sort
    # puts `exact` first deliberately, so that a doubtful pair never heads the report, and
    # at 145 groups that ordering put every single `plural` group past a 15-group window
    # with no way to step over it. The fold that finds those pairs was added precisely so
    # they could be worked through, so the report was withholding the thing it had just
    # learned to see.
    #
    # Both halves are cheap because the expensive half is unchanged: `duplicate_page_groups`
    # reads every page in the wiki either way, and these only choose which of its answers
    # are serialized.
    match = (request.args.get("match") or "").strip().lower()
    # **An unknown filter is refused rather than ignored**, and that direction is the whole
    # point: a typo silently falling through to "everything" would hand back 15 exact
    # groups to a caller that asked for plurals, which reads as "there are no plural
    # pairs" — a confident wrong answer about the very thing being looked for. Listing the
    # accepted values names the call that works rather than the constraint.
    if match and match not in _DUPLICATE_MATCHES:
        return {"error": (f"unknown match {match!r} — use one of "
                          f"{', '.join(sorted(_DUPLICATE_MATCHES))}, or omit it for all"),
                "code": "BAD_MATCH"}, 400
    try:
        offset = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        return {"error": "offset must be a whole number", "code": "BAD_OFFSET"}, 400
    try:
        limit = int(request.args.get("limit") or _MCP_MAX_FINDINGS)
    except ValueError:
        return {"error": "limit must be a whole number", "code": "BAD_LIMIT"}, 400
    # Clamped rather than refused, the same choice `output_budget` makes: a caller asking
    # for more than the ceiling wants as much as it can get, not an error. The ceiling
    # exists because a group carries a path and a title per page, and this file already
    # records a report that shipped 331KB to describe one page — bounding the obvious
    # container is what stops that.
    limit = max(1, min(limit, _MCP_MAX_DUPLICATE_GROUPS))
    try:
        groups = duplicate_page_groups()
    except OSError as e:
        return {"error": f"scan failed: {e}", "code": "SCAN_FAILED"}, 500
    scanned = len(groups)
    if match:
        groups = [g for g in groups if g.get("match") == match]
    # **`groups_total` counts the groups that MATCHED, not every group in the wiki**, and
    # getting that backwards would make paging unable to terminate: a caller stepping
    # `offset` through a filtered view has to be told how long that view is, not how long
    # some other one is. `groups_scanned` keeps the whole report's size in view so a
    # filtered answer still says what it was drawn from. An offset past the end returns an
    # empty page rather than an error — that is how a pager knows it is done.
    page = groups[offset:offset + limit]
    return {"ok": True, "groups": page,
            "groups_total": len(groups),
            "groups_scanned": scanned,
            "offset": offset,
            "match": match or "all",
            "pages_total": sum(len(g["pages"]) for g in groups)}


@app.route("/api/mcp/curate/create", methods=["POST"])
def api_mcp_create():
    """Create a page that does not exist yet, for a caller holding `curate_key`.

    **Asked for by a cleanup client trying to split a 500,000-character page**: *"write_page
    can't create new ones; it refuses a path that doesn't exist… or I can only move material
    to pages that already exist."* True — `_mcp_write_target` answers 404 on a missing file,
    deliberately, because a whole-page rewrite of nothing is not a rewrite. But the repair
    this project names for a RATCHET section is *splitting it into its own page*, and that
    is unreachable without a way to make one.

    **CURATE tier rather than write, and the reason is the write tier's own test.** That
    tier is "touches ONE page and is revertable from that page's history" — and a create
    fails the second half: a page that did not exist has no prior version, so
    `/wiki/<path>/history` cannot undo it. Undoing a create means `merge_pages` or
    `rename_page`, both of which are curate. A new page is also wiki-wide in the sense
    rename is: its title enters the autolinker's map, so every page mentioning that name
    links to it from the next relink onwards.

    **It does NOT expose `create_file`.** That tool belongs to an ingest folding in a
    source — it demands a source page first, derives `raw_source`, and enforces the heading
    rules against a model composing blind over a forty-minute unattended run. A curation
    client splitting a page it has read is doing none of that, and `done()`'s completeness
    guards would refuse it outright. So this is the editor's shape, like `/api/mcp/write`:
    the structural checks and nothing from the accretion machinery.

    **The frontmatter is built here, not accepted from the caller**, which is the one place
    this differs from `write_page` taking a whole document. `created`/`updated` must be real
    dates; `type` is derivable from the directory and `heal_pages` repairs it from there
    anyway, so letting a client set it only creates drift to repair; and `sources:` starts
    empty because a topic page split off another page has no source of its own yet — the
    next ingest that cites it will add one. `content` is therefore the BODY, and `ensure_h1`
    puts the page's own heading on it.

    Deliberately **not** rebuilding the index: `_rebuild_index` reads every page, and a
    twenty-page split would pay that twenty times for a file the next ingest or restart
    rebuilds anyway.
    """
    ok, err = _api_auth("curate_key")
    if not ok:
        return err
    data = request.get_json(silent=True) or {}

    path, perr = _mcp_path(data.get("path", ""))
    if perr:
        return perr, 400
    p = REPO_ROOT / path
    if p.exists():
        # Not an error to work around: the caller wanted a new page and there is one there.
        # Name the call that writes to it (principle 4) rather than only refusing.
        return {"error": f"{path} already exists — use write_page to replace it, or "
                         f"replace_passage to change part of it",
                "code": "EXISTS"}, 409

    # The directory decides `type:`, so a page outside the three content directories has no
    # type to derive and no business being created here. wiki/sources/ is refused by
    # immutable_page_reason below for its own reason: a source page is the snapshot of what
    # a source said, and one invented by a curation pass is evidence of nothing.
    parts = Path(path).parts
    subdir = parts[1] if len(parts) > 2 else ""
    page_type = _RENAME_DIR_TYPE.get(subdir)
    why = immutable_page_reason(p)
    if why:
        return {"error": why, "code": "IMMUTABLE"}, 400
    if not page_type:
        return {"error": f"a page goes in entities/, concepts/ or synthesis/ — "
                         f"{path} is in {subdir or 'wiki/'}",
                "code": "BAD_DIR"}, 400

    if not _SLUG_RE.fullmatch(p.stem):
        # The correction is mechanical, so give it rather than restating the rule — the
        # same reasoning rename_page's own slug refusal carries.
        fix = re.sub(r"[^a-z0-9]+", "-", p.stem.lower()).strip("-")
        hint = (f" Did you mean wiki/{subdir}/{fix}.md ?"
                if fix and _SLUG_RE.fullmatch(fix) else "")
        return {"error": f"filename is not a valid slug: {p.name}. Page files are "
                         f"lowercase-hyphenated — letters, digits and single hyphens "
                         f"only.{hint}", "code": "BAD_SLUG"}, 400

    title = (data.get("title") or "").strip()
    if not title:
        return {"error": "title is required", "code": "NO_TITLE"}, 400
    content = data.get("content")
    if not isinstance(content, str) or not content.strip():
        return {"error": "content must be a non-empty string (the page BODY — the "
                         "frontmatter is written for you)", "code": "BAD_CONTENT"}, 400

    today = datetime.date.today().isoformat()
    body = ensure_h1(content.strip() + "\n", title)
    page = (f"---\ntitle: {fm_quote(title)}\ntype: {page_type}\ntags: []\n"
            f"created: {today}\nupdated: {today}\nsources: []\n---\n\n{body}")

    budget_tokens = _mcp_budget()
    with output_budget(budget_tokens):
        # Same truncation shape as a rewrite, against an empty "old": a body cut off at the
        # token ceiling is a cut response whether or not a page was there before it.
        why = _truncation_refusal("", page, output_budget_tokens() * 4,
                                  bool(data.get("acknowledge_shrink")))
        if why:
            return {"error": f"refused — {why}", "code": "TRUNCATION"}, 409
        rel = p.resolve().relative_to(WIKI_DIR.resolve()).as_posix()
        begin_write_scope()
        with write_reason("mcp-create"):
            _atomic_write(p, page)
        linked = ""
        try:
            linked = _autolink({"path": f"wiki/{rel}"})
        except (OSError, ValueError) as e:
            # Saved before linked, the ordering wiki_save pins: losing the text to a link
            # would be the worse trade.
            log.warning("api_mcp_create: autolink failed for %s: %s", rel, e)
        log.info("api_mcp_create %s: %d chars, type=%s; %s",
                 rel, len(page), page_type, linked or "no links changed")
        return {"ok": True, "path": f"wiki/{rel}", "type": page_type,
                "bytes": len(page), "autolink": linked,
                "note": "the wiki index is rebuilt by the next ingest or restart"}


@app.route("/api/mcp/curate/fields", methods=["POST"])
def api_mcp_fields():
    """Set a page's `aliases:`, `no_autolink:` or `deprecated:` without rewriting it.

    `agent.set_page_fields` shared; see that function for why these three and why the
    curate tier. The short of it: they were the only frontmatter fields with no
    non-rewrite exit, so on a page past the practical rewrite size the repair this project
    documents for a bleeding common-word title — a disambiguated title plus
    `no_autolink: true` — was unreachable, and a bad alias, which produces WRONG links
    rather than missing ones, could only be undone by hand.

    The body is never read or written, so this costs one read and one write at any page
    size and runs no autolink pass. A refusal is a 409 with the text the guard wrote,
    because which guard fired is the thing worth finding.
    """
    ok, err = _curate_auth()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    rel, perr = _mcp_path(data.get("path", ""))
    if perr:
        return perr, 400
    kw = {}
    for _name in ("add_aliases", "remove_aliases"):
        _v = data.get(_name)
        if _v is None:
            continue
        if isinstance(_v, str):
            _v = [_v]
        if not isinstance(_v, list) or any(not isinstance(x, str) for x in _v):
            return {"error": f"{_name} must be a list of strings",
                    "code": "BAD_ARGS"}, 400
        kw[_name] = _v
    for _name in ("no_autolink", "deprecated"):
        _v = data.get(_name)
        if _v is None:
            continue
        if not isinstance(_v, bool):
            return {"error": f"{_name} must be true or false", "code": "BAD_ARGS"}, 400
        kw[_name] = _v
    if not kw:
        return {"error": "nothing asked for — set at least one of "
                         + ", ".join(SETTABLE_PAGE_FIELDS)
                         + " (aliases via add_aliases / remove_aliases)",
                "code": "BAD_ARGS"}, 400
    init_session()
    r = set_page_fields(rel, **kw)
    if r.get("error"):
        return {"error": r["error"], "code": "REFUSED"}, 409
    log.info("api_mcp_fields %s: %s", rel, ", ".join(r["changed"]) or "no change")
    return r


@app.route("/api/mcp/curate/rename", methods=["POST"])
def api_mcp_rename():
    """Rename a page, carrying its title, history and every inbound link.

    `agent.rename_page` shared, not reimplemented — it was moved out of
    `tools/rename_page.py` for this, since 205 lines of top-level script could be reached
    by nothing in-process. `dry_run` is honoured and is the sane first call: it reports how
    many pages a rename would touch before touching any of them.
    """
    ok, err = _curate_auth()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    old, new = (data.get("path") or "").strip(), (data.get("new_path") or "").strip()
    for p in (old, new):
        _, perr = _mcp_path(p)
        if perr:
            return perr, 400
    title = data.get("new_title")
    if title is not None and not isinstance(title, str):
        return {"error": "new_title must be a string", "code": "BAD_ARGS"}, 400
    init_session()
    r = agent_rename_page(old, new, new_title=(title or None),
                          dry_run=bool(data.get("dry_run")))
    if r.get("error"):
        return {"error": r["error"], "code": "REFUSED",
                "suggested_path": r.get("suggested_path", "")}, 409
    log.info("api_mcp_rename %s -> %s: %d repointed, %d stripped across %d page(s)%s",
             old, new, r["repointed"], r["stripped"], r["pages_touched"],
             " (dry run)" if r["dry_run"] else "")
    r["revert"] = f"/wiki/{PurePosixPath(new).relative_to('wiki').as_posix()}/history"
    return r


@app.route("/api/mcp/curate/merge", methods=["POST"])
def api_mcp_merge():
    """Fold one page into another and delete the loser.

    **The only destructive call in this system, which is why it is the one that most needed
    the snapshot it did not have.** `merge_page` writes the SURVIVOR and never writes the
    loser, so `loser.unlink()` walked past `_atomic_write` and therefore past
    `_snapshot_version` — what `wiki/.history/<loser>/` held was the content from before
    the loser's last write, not its final state. It snapshots first now, stamped `merge`,
    so `/wiki/<loser>/history` still answers for a page that no longer exists.

    `dry_run` defaults to TRUE here, unlike every other route. A merge refuses while the
    loser still says anything the survivor does not, and that refusal is the useful output
    — so the default call is the one that reports rather than the one that destroys.
    """
    ok, err = _curate_auth()
    if not ok:
        return err
    data = request.get_json(silent=True) or {}
    loser, survivor = (data.get("loser") or "").strip(), (data.get("survivor") or "").strip()
    for p in (loser, survivor):
        _, perr = _mcp_path(p)
        if perr:
            return perr, 400
    if loser == survivor:
        return {"error": "loser and survivor are the same page", "code": "BAD_ARGS"}, 400
    # Default TRUE: the dry run is the report, and a destructive default is the wrong way
    # round for the one call that deletes.
    dry = data.get("dry_run")
    dry = True if dry is None else bool(dry)
    init_session()
    try:
        r = agent_merge_page(
            _wiki_rel(loser), _wiki_rel(survivor),
            carry=bool(data.get("carry")), dry_run=dry,
            strict_summary=bool(data.get("strict_summary")))
    except Exception as e:                                   # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}", "code": "FAILED"}, 500
    if r.get("refused"):
        return {"ok": False, "refused": r["refused"], "detail": r}, 409
    log.info("api_mcp_merge %s -> %s%s", loser, survivor, " (dry run)" if dry else "")
    r["ok"] = True
    r["dry_run"] = dry
    if not dry and r.get("deleted"):
        r["deleted_content_at"] = f"/wiki/{r['deleted']}/history"
    return _mcp_clip(r)


def _wiki_rel(path: str) -> str:
    """`wiki/entities/x.md` -> `entities/x.md`. merge_page takes wiki-relative paths while
    every MCP route speaks repo-relative ones, and mixing the two is how a path argument
    silently addresses the wrong tree."""
    return PurePosixPath(path).relative_to("wiki").as_posix()


@app.route("/api/mcp/search")
def api_mcp_search():
    """Search the wiki. `search_wiki_core` is shared with the agent's own search tool."""
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    q = (request.args.get("q") or "").strip()
    if not q:
        return {"error": "q is required", "code": "BAD_QUERY"}, 400
    try:
        limit = max(1, min(int(request.args.get("limit", 20)), 100))
    except (TypeError, ValueError):
        limit = 20
    res = search_wiki_core(q, WIKI_DIR)
    if res.get("error"):
        return {"error": res["error"], "code": "SEARCH_ERROR"}, 400
    # Each hit carries an absolute `path` as a Path object, which is not JSON and would
    # 500 the route; `rel` is the wiki-relative string every other tool here speaks, and
    # it is what a caller feeds back to read_page. The absolute path is also the server's
    # filesystem layout, which is nothing a client needs.
    hits = []
    for h in (res.get("results") or [])[:limit]:
        hits.append({"path": h.get("rel") or str(h.get("path", "")),
                     "title": h.get("title", ""), "score": h.get("score", 0)})
    return {"ok": True, "query": q, "count": len(hits),
            "keywords": res.get("keywords") or [], "results": hits}


@app.route("/api/mcp/report")
def api_mcp_report():
    """Everything `page_report.py` finds mechanically wrong with one page.

    The point of exposing this rather than only the text: every check in that tool is
    report-only *because* the repair is a judgement about what the page is for — which is
    the job an MCP client is for. RATCHET in particular names sections no agent tool can
    consolidate at the ingest's budget.

    Imported lazily so a missing or broken report tool cannot stop the server booting;
    the rest of `/api/mcp/*` is useful without it.
    """
    ok, err = _api_auth("mcp_key")
    if not ok:
        return err
    path, perr = _mcp_path(request.args.get("path", ""))
    if perr:
        return perr, 400
    p = REPO_ROOT / path
    if not p.is_file():
        return {"error": f"no page at {path}", "code": "NOT_FOUND"}, 404
    try:
        import page_report
    except Exception as e:
        return {"error": f"page_report unavailable: {e}", "code": "UNAVAILABLE"}, 503
    with output_budget(_mcp_budget()):
        r = page_report.analyze(p)
        # Read INSIDE the scope. It was read after the block closed, so the reply reported
        # the ingest provider's 16,384 while the findings beside it had been computed
        # against the caller's budget -- a payload disagreeing with itself about which
        # sections are rewritable.
        budget_tokens = output_budget_tokens()
    # The Path and the parsed section bodies are for the CLI's printer; a JSON caller
    # wants the findings, and shipping whole section texts here would re-send the page.
    out = {k: v for k, v in r.items() if k not in ("page", "sections")}
    out["sections"] = [{"name": s["name"], "chars": s["chars"],
                        "generated": s["generated"], "is_title": s["is_title"]}
                       for s in r.get("sections", [])]
    out = _mcp_clip(out)
    # And cap the NUMBER of findings per check, not only each one's length. REPEATS is
    # combinatorial — every similar pair of paragraphs is an entry, so nine of them are
    # thirty-six — which is why clipping the excerpts still left a 26KB reply for a 40KB
    # page. `page_report.py`'s own CLI caps this at 15 for exactly this reason and this
    # route is a display like any other; the full count is kept so a capped list says how
    # much it is standing in for rather than quietly looking complete.
    for k, v in list(out.items()):
        # `sections` is the page's structural map, not a findings list: truncating it hands
        # back an outline that denies the page's own content, which is the failure the H1
        # rule is recorded for. Capping it was a blanket applied one key too wide.
        if k == "sections":
            continue
        if isinstance(v, list) and len(v) > _MCP_MAX_FINDINGS:
            out[k] = v[:_MCP_MAX_FINDINGS]
            out[f"{k}_total"] = len(v)
    out["ok"] = True
    out["budget_tokens"] = budget_tokens
    return out


#: Findings reported per check. `page_report.py`'s CLI defaults to 15 for the same reason.
_MCP_MAX_FINDINGS = 15

#: Accepted `match` filters on the duplicate report — `agent.DUPLICATE_MATCH_KINDS`, not a
#: second list. A rule added to `duplicate_page_groups` must become a value this route
#: accepts; respelling the set here is how it would become one this route rejects instead.
_DUPLICATE_MATCHES = frozenset(DUPLICATE_MATCH_KINDS)

#: Ceiling on one page of duplicate groups. Higher than `_MCP_MAX_FINDINGS` because a
#: group is a few titles and paths rather than page excerpts, and a cleanup works through
#: the list rather than reading one finding.
_MCP_MAX_DUPLICATE_GROUPS = 60


# ---------------------------------------------------------------------------
# The MCP endpoint a REMOTE client connects to
# ---------------------------------------------------------------------------
#
# **`mcp_server.py` is a stdio server, and a stdio server cannot be reached from where
# this is actually used.** Reported as *"Im using claude in apps on my phone and windows.
# so like i have no server... There's no filesystem access anywhere in this program. I
# don't understand what you've done."* — and that is right, it was built for the wrong
# transport. A stdio MCP server is a PROCESS THE CLIENT LAUNCHES on the machine the client
# runs on: it needs a Python interpreter, a checkout and a key file beside the client. An
# account-level connector on claude.ai is the opposite arrangement — Anthropic's backend
# connects OUT to an HTTPS URL, from infrastructure that will never run this repo — so
# there is no machine to put a file on, and a phone most certainly is not one.
#
# So the transport was the only thing wrong, and the fix is small because of it. The work
# is already here (`/api/mcp/*`), the key tiers are already here, and the JSON-RPC
# dispatch is already written and transport-agnostic. This route is the HTTPS mouth on the
# same body: `mcp_server.handle_message` decides what every method does for BOTH, so the
# two transports cannot drift about which tools exist or what a refusal says.
#
# **The loopback client is what makes that reuse honest.** `call_tool` takes a client with
# `.get`/`.post` and turns a tool call into a request against `/api/mcp/*`; reimplementing
# the eight tools' argument marshalling here would be a second copy of the one thing most
# worth having one of. `_McpLoopbackClient` duck-types it and dispatches through the REAL
# WSGI stack, so a tool call over the connector takes exactly the route, the auth check
# and the guards an external call takes. The cost is a nested dispatch per tool call,
# which at this volume is nothing.

class _McpLoopbackClient:
    """`mcp_server.Client`'s interface, answered in-process instead of over the network.

    It goes through `app.test_client()` rather than calling the view functions directly,
    and that is deliberate: the routes read `request.args`, check `_api_auth` and build
    their own JSON, so dispatching for real is the only version where the connector and
    an external HTTP caller cannot get different answers. The key travels in the header
    exactly as it would from outside, so the per-route tier checks still do the deciding —
    this class grants nothing.
    """

    def __init__(self, key: str, curate_key: str = "",
                 budget: int = 0):
        self.key = key
        #: Advertised tools follow this, via `mcp_server.tools_for`. Empty means the
        #: curation tools are not offered at all, which is the honest shape: a tool that
        #: always answers 501 costs the model a call and names no move it can make.
        self.curate_key = curate_key
        self.budget = budget or mcp_server_default_budget()
        #: What `serverInfo.version` reports. It travels on the client object rather than
        #: being read by `mcp_server.py`, because that module must not import the server —
        #: the same duck-type channel `curate_key` and `budget` already use.
        self.server_version = deployed_version_cached()

    def _key_for(self, route: str) -> str:
        if "/curate/" in route and self.curate_key:
            return self.curate_key
        return self.key

    def _headers(self, route: str) -> dict:
        return {"Authorization": f"Bearer {self._key_for(route)}",
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest"}

    def get(self, route: str, **params) -> dict:
        params.setdefault("budget", self.budget)
        qs = {k: v for k, v in params.items() if v not in (None, "")}
        return self._unwrap(app.test_client().get(
            route, query_string=qs, headers=self._headers(route)), route)

    def post(self, route: str, **body) -> dict:
        body.setdefault("budget", self.budget)
        return self._unwrap(app.test_client().post(
            route, json=body, headers=self._headers(route)), route)

    @staticmethod
    def _unwrap(resp, route: str) -> dict:
        """Turn a route's reply into a dict, or raise `ApiError` the way the real client
        does — so a refusal reaches the model as text it can act on rather than as a
        JSON-RPC error it cannot."""
        try:
            body = resp.get_json()
        except Exception:                                      # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise _mcp_module().ApiError(
                f"{route} did not answer JSON (HTTP {resp.status_code}). This is a bug in "
                f"Lobotomy, not in your request; the server log has the detail.")
        if resp.status_code >= 400:
            raise _mcp_module().ApiError(body.get("error") or f"HTTP {resp.status_code}")
        return body


def _mcp_remote_auth():
    """Which tier this connector presented, by comparing the bearer against both keys.

    **The URL is one and the capability follows the key**, which is a departure from
    "a route's address is its tier" and the right one here: an account-level connector is
    configured once with a single URL and a single credential, so a second URL for the
    curation tier would mean a second connector and a user choosing between them per
    question. The authorization is unchanged — every tool call goes through the real
    `/api/mcp/*` route, each of which checks its own key, so presenting `mcp_key` and
    asking for a merge is refused there as it always was. This only decides which key is
    forwarded and therefore which tools are ADVERTISED.

    Fails closed, and compares with `hmac.compare_digest` for `_api_auth`'s reason: this
    route needs no login, so a plain `!=` leaks the key to anyone who can time the reply.
    """
    write, curate = _api_key("mcp_key"), _api_key("curate_key")
    if not write and not curate:
        return None, ({"error": "MCP is not configured — generate a key on /settings",
                       "code": "NOT_CONFIGURED"}, 501)
    auth = request.headers.get("Authorization", "").strip()
    if not auth.startswith("Bearer "):
        return None, ({"error": "Authorization header required: Bearer <token>",
                       "code": "UNAUTHORIZED"}, 401)
    tok = auth[7:].strip()
    # Curate first: that key reaches the write routes too, so matching it must not be
    # masked by the write key, and a holder of it is entitled to the larger tool set.
    if curate and hmac.compare_digest(tok, curate):
        return _McpLoopbackClient(key=write or curate, curate_key=curate), None
    if write and hmac.compare_digest(tok, write):
        return _McpLoopbackClient(key=write), None
    return None, ({"error": "Invalid API key", "code": "FORBIDDEN"}, 403)


def _mcp_request_label(msg: dict) -> str:
    """What this JSON-RPC message asked for, in a few words.

    A `tools/call` is labelled by its TOOL and target rather than by the method, because
    "tools/call" is the same four words on every interesting line in the file. The
    argument preview comes from `mcp_server.call_preview`, which lives beside the tool
    catalogue so the two cannot drift about what a tool's arguments are called.
    """
    method = str(msg.get("method") or "?")
    if method != "tools/call":
        return method
    params = msg.get("params") or {}
    name = str(params.get("name") or "?")
    try:
        return _mcp_module().call_preview(name, params.get("arguments") or {})
    except Exception:                                          # noqa: BLE001
        # A label must never be the reason a request fails, or logging the call becomes
        # more dangerous than not logging it.
        return f"tools/call {name}"


def _mcp_outcome(reply) -> str:
    """How it went, in the same line — so silence means "never arrived" and nothing else.

    A refusal is a RESULT here (`isError`), not a transport error, because every guard in
    this system names the call that works and the model has to read that text. So "200 OK"
    is true of a refused call and useless: the outcome has to come from the body.
    """
    if reply is None:
        return "ok (notification)"
    if "error" in reply:
        err = reply.get("error") or {}
        return f"JSON-RPC error {err.get('code')}: {str(err.get('message'))[:80]}"
    result = reply.get("result") or {}
    if result.get("isError"):
        text = ""
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                text = str(block.get("text") or "")
                break
        # One line: a refusal is prose with newlines in it, and the first sentence is the
        # part that says which guard fired.
        flat = " ".join(text.split())
        return f"REFUSED: {flat[:140]}" + ("…" if len(flat) > 140 else "")
    if "tools" in result:
        return f"ok, {len(result['tools'])} tools"
    if "protocolVersion" in result:
        return f"ok, protocol {result['protocolVersion']}"
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            return f"ok, {len(str(block.get('text') or '')):,} chars"
    return "ok"


@app.route("/mcp", methods=["POST"])
def mcp_endpoint():
    """MCP over HTTPS: the URL you add as a connector in your Claude account.

    One POST carries one JSON-RPC message (or a batch of them) and the reply comes back as
    `application/json`. No session id, no event stream, nothing kept between calls — the
    tools are stateless already, which is why the stateless shape of this transport costs
    nothing here.

    **`GET` deliberately answers 405**, which the transport spec permits for a server that
    offers no standalone event stream. Holding an SSE stream open would park a thread of a
    server that also renders the wiki and runs ingests, for a feature nothing here needs.

    **Every call is logged with the method, the protocol version and the Accept header,
    and that is the point.** I cannot test this against claude.ai from a development
    sandbox, and the third-party accounts of what its connector sends disagree. An empty
    log would then be unreadable in exactly the way CLAUDE.md has already been burned by —
    "it never arrived" and "it arrived and I answered something it disliked" look the same
    from here. One line per call tells us which.
    """
    try:
        _mcp = _mcp_module()
    except Exception as e:                                     # noqa: BLE001
        log.exception("MCP endpoint unavailable")
        return {"error": f"MCP module unavailable: {e}", "code": "UNAVAILABLE"}, 503

    client, err = _mcp_remote_auth()
    if err:
        # 401 must carry WWW-Authenticate: a client that asks what scheme to use and is
        # told nothing cannot retry with a credential it already has.
        body, status = err
        resp = make_response(body, status)
        if status == 401:
            resp.headers["WWW-Authenticate"] = 'Bearer realm="lobotomy"'
        return resp

    msg = request.get_json(silent=True)
    batch = isinstance(msg, list)
    msgs = msg if batch else [msg]
    if not msgs or not all(isinstance(m, dict) for m in msgs):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}, 400

    # **One line per MESSAGE, naming what was asked and how it went.** The first version
    # logged only the method, which says a call ARRIVED and nothing about what it wanted —
    # half a diagnostic, and the half you already have from the access log. This is the
    # only window onto what a connector is doing: an ingest's tool calls stream to the chat
    # page and get saved to a transcript, and nothing anywhere records an MCP client's.
    replies = []
    for m in msgs:
        _t0 = time.monotonic()
        reply = _mcp.handle_message(client, m)
        _ms = int((time.monotonic() - _t0) * 1000)
        if reply is not None:
            replies.append(reply)
        # Pipe-separated, not "-> ", because a merge or rename preview ALREADY contains
        # "-> <destination>" and two arrows on one line read as one chain: the first
        # version printed `merge_pages a.md -> b.md -> ok`, which invites you to read b.md
        # as the outcome.
        log.info("MCP %s%s | %s | %dms%s",
                 _mcp_request_label(m), " [batch]" if batch else "",
                 _mcp_outcome(reply), _ms,
                 # Protocol and Accept only on `initialize`, which is where transport
                 # negotiation is the suspect. On every line they are the same two values
                 # repeated for ever, and a poller is a log writer.
                 f" (protocol {request.headers.get('MCP-Protocol-Version', '-')}, "
                 f"accept {request.headers.get('Accept', '-')})"
                 if m.get("method") == "initialize" else "")
    if not replies:
        # Every message was a notification. 202 with no body is what the spec asks for,
        # and answering a notification is a protocol error some clients treat as fatal.
        return "", 202
    return (replies if batch else replies[0])


# ---------------------------------------------------------------------------
# The MCP write tier
# ---------------------------------------------------------------------------
#
# **Capability follows the credential, which the server verifies — never a claim the
# client makes.** Asked for as *"I don't want the script and dumb Gemini to have access to
# this, but the mcp is higher access for higher quality, more human interactions."* The
# ingest agent calls `agent.py` in-process with no key and keeps every guard; a caller
# presenting `api.mcp_key` reaches these routes. Nothing here is reachable from the agent's
# tool table, and nothing here changes it.
#
# **The budget must never become an authorization parameter.** It is self-declared and
# unverifiable, so if write latitude scaled with it any client would escalate by claiming
# a bigger number. It sizes how much text a READ hands back and nothing else; these routes
# read it only to judge truncation, where a bigger claim makes the check STRICTER rather
# than more permissive.
#
# What this tier drops, all of it ingest-accretion machinery that a directed reorganize is
# not doing: read-before-write coverage (stateless, and a rewrite has the text by
# construction), the 40% shrink refusal (consolidating IS shrinking — that guard exists to
# catch a model running out of room, which is what `_truncation_refusal` replaces), the
# heading rules and the summary-accretion check (`heal_pages` absorbs most of those at
# startup anyway).
#
# What it keeps, because each is structural rather than stylistic: containment,
# `immutable_page_reason` (source pages and the generated ones), and truncation.

#: A body ending in one of these is a finished thought. Anything else — a bare word, a
#: dangling comma, half a markdown link — is what a response cut off at the ceiling
#: looks like.
_SENTENCE_END = tuple(".!?:\"'`)]}*_|-")


def _truncation_refusal(old_body: str, new_body: str, budget_chars: int,
                        acknowledged: bool = False) -> "str | None":
    """Why this rewrite looks like one that ran out of room, or None.

    **This is the one guard the web editor legitimately lacks and an MCP write legitimately
    needs**, and the asymmetry is not about trust: a human editing a textarea does not
    silently stop typing at a token ceiling, and a model does. `update_file`'s 40% shrink
    refusal is the agent-path answer, and it is the wrong one here — consolidating a page
    IS shrinking it, so a guard that refuses a cut would refuse the whole point.

    So the test is for the SHAPE of a truncation rather than its size:

    - **It ends mid-thought.** A response cut at the ceiling stops on a bare word or half a
      link; a finished rewrite ends on punctuation or a structural character. This is the
      direct signature and the cheapest one.
    - **It fills the caller's own declared budget.** Within 5% of what the client said it
      can emit is overwhelmingly a client that hit the wall rather than one that happened
      to need exactly that much. Note the direction: a LARGER declared budget makes this
      check fire sooner relative to the text, so the budget cannot buy latitude here.
    - **It lost the frontmatter or the H1.** Those sit at the TOP, so losing them means the
      write began somewhere other than the beginning — a different failure from running out
      at the end, and one that destroys `created:`, `raw_source:` and `type:`.

    A big deliberate cut is legitimate and gets a flag rather than a refusal
    (`acknowledged`), which is `allow_shrink`'s bargain: the caller states the intent and
    the write proceeds. Every one of these is revertable from `/wiki/<path>/history`
    regardless — that is what makes a flag an acceptable answer instead of a wall.

    **The mid-thought test deliberately has NO flag, and that is not an oversight.** A
    flag saying "I meant to stop there" is exactly the flag a response that stopped
    involuntarily would set, since it cannot tell: `acknowledge_shrink` works because the
    caller knows something the server does not (it intends a cut), and nothing is known
    here that the shape does not already say. So the escape is a different CALL rather
    than a louder claim — `replace_text`, which the refusal names and which succeeds,
    satisfying principle 4 without a switch that turns the check off.
    """
    new_stripped = new_body.rstrip()
    if not new_stripped:
        return "the new content is empty — nothing is written by an empty rewrite."
    # A page whose last line is a HEADING is not a truncation shape — an empty trailing
    # section ("## Sources" with the list injected by the server, a section left for the
    # next ingest) ends on a bare word by construction, and refusing it would refuse a
    # legitimate page for looking like a cut one.
    _last = new_stripped.rsplit("\n", 1)[-1].strip()
    _is_heading_tail = bool(re.match(r"^#{1,6}[ \t]+\S", _last))
    if not _is_heading_tail and not new_stripped.endswith(_SENTENCE_END):
        tail = new_stripped[-60:].replace("\n", " ")
        return (f"the content ends mid-thought, which is what a response cut off at its "
                f"output ceiling looks like: …{tail!r}. Send the rewrite complete, or use "
                f"replace_text to change part of the page instead of re-emitting all of it.")
    if budget_chars and len(new_body) >= budget_chars * 0.95:
        return (f"the content is {len(new_body):,} chars against a declared budget of "
                f"{budget_chars:,} — within 5% of your own stated ceiling, which is far "
                f"more often a response that ran out of room than one that needed exactly "
                f"that much. Use replace_text for a page this size.")
    if not new_body.lstrip().startswith("---"):
        return ("the frontmatter is missing from the top of the content. It carries "
                "created:, raw_source: and type:, which are not recoverable from the body.")
    if "\n# " not in new_body[:4000] and not new_body.lstrip().startswith("# "):
        if "\n# " in old_body[:4000] or old_body.lstrip().startswith("# "):
            return ("the page's `# Title` H1 is missing from the content. Every page opens "
                    "with one, and heal_pages backfills it from title: — but losing it "
                    "here means the rewrite did not start at the beginning.")
    _old_cmp, _new_cmp = _unlinked_len(old_body), _unlinked_len(new_body)
    if _old_cmp >= 2000 and _new_cmp < _old_cmp * 0.6 and not acknowledged:
        _pct = 100 - int(_new_cmp / _old_cmp * 100)
        return (f"this cuts the page by {_pct}% ({_old_cmp:,} chars of prose to "
                f"{_new_cmp:,}; links discounted). That is legitimate when you are "
                f"consolidating, so pass acknowledge_shrink=true to say so — but it is "
                f"also what a rewrite that silently condensed looks like, and the two are "
                f"indistinguishable from here.")
    return None


#: Longest quoted excerpt in a JSON finding. The CLI clips to 100 for a terminal line;
#: this is roomier because a caller is deciding what to DO about the finding, and still
#: bounded because it is not the page.
_MCP_EXCERPT = 300


def _mcp_clip(obj, limit: int = _MCP_EXCERPT):
    """Bound every quoted excerpt in a findings tree.

    **Dropping the section bodies was not enough and the gap was 8×.** A REPEAT finding
    quotes BOTH copies of a paragraph in full, so a page with nine similar paragraphs
    produced thirty-six pairs and a **331KB reply describing a 40KB page** — and the page
    this tool was written for is 223KB, where the same shape is megabytes. The lesson is
    `_section_outline`'s `max_blocks` one, a level down: bounding the obvious container
    bounds nothing while the items inside it are unbounded.

    Clipped rather than dropped, because a finding whose text you cannot see is one you
    cannot act on — the excerpt locates it, and `read_page` on that section gives the
    rest.
    """
    if isinstance(obj, str):
        return obj if len(obj) <= limit else obj[:limit - 1] + "…"
    if isinstance(obj, dict):
        return {k: _mcp_clip(v, limit) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_mcp_clip(v, limit) for v in obj]
    return obj


@app.route("/api/search")
def api_search():
    ok, err = _api_auth()
    if not ok:
        return jsonify(err[0]), err[1]
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "q parameter required"}), 400
    res = search_wiki_core(q, WIKI_DIR)
    if res["error"]:
        return jsonify({"error": res["error"]}), 400
    return jsonify({
        "keywords": res["keywords"],
        "scope": res["scope"],
        "results": [
            {"title": r["title"], "path": r["rel"], "snippet": r["snippet"],
             "created": r["created"], "score": r["score"]}
            for r in res["results"]
        ],
    })


# 1x1 transparent GIF — the bookmarklet loads /save as an <img>, so a successful
# save can be acknowledged without opening a window or navigating the page.
_BEACON_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01"
    b"\x00\x00\x02\x02D\x01\x00;"
)


def _beacon_ok():
    """Success response for beacon mode: a real image, so the <img> fires onload."""
    from flask import Response
    r = Response(_BEACON_GIF, mimetype="image/gif")
    r.headers["Cache-Control"] = "no-store"
    return r


def _save_done(beacon: bool, close: bool, url: str, msg: str):
    """How /save reports success, by how it was called.

    close=1 exists because the fallback used to navigate the article tab to /save and
    redirect back, which reloads the article and loses the reader's place — and on a site
    whose CSP blocks the beacon, that happened on every single save. Closing a background
    tab instead leaves the article untouched.
    """
    if beacon:
        return _beacon_ok()
    if close:
        from flask import Response
        return Response(
            "<!doctype html><title>Saved</title>"
            "<script>window.close()</script>"
            "<body style=\"font:15px system-ui,sans-serif;padding:28px;color:#222\">"
            f"{msg}. You can close this tab.</body>",
            mimetype="text/html")
    return redirect(url + "#lobotomy-saved")


@app.route("/save")
def save_redirect():
    """
    Bookmarklet save endpoint. Two modes, both plain GET — never fetch(), so a
    page's CORS policy can't block it:

      ?beacon=1  → returns a 1x1 GIF. The bookmarklet requests this as an <img>,
                   so nothing opens and nothing navigates. Only the page's
                   img-src CSP can stop it, and failure is detectable (onerror).
      ?close=1   → returns a page that closes itself. The bookmarklet opens this
                   in a background tab when the beacon is blocked, which leaves
                   the article tab alone. Sites with a strict img-src — Wikipedia
                   is the one people hit — take this path on every save.
      (default)  → saves and redirects back to the article. Last resort, for when
                   the popup is blocked too.
    """
    url    = request.args.get("url",   "").strip()
    title  = request.args.get("title", "").strip()
    key    = request.args.get("key",   "").strip()
    beacon = request.args.get("beacon") == "1"
    close  = request.args.get("close")  == "1"

    # These land inside YAML frontmatter — newlines would inject fields, and a
    # double quote in a page title (very common) would corrupt the title: line.
    url   = _normalize_capture_url(re.sub(r"\s+", "", url))
    title = re.sub(r"\s+", " ", title).replace('"', "'")[:300]

    # Errors deliberately return non-image responses even in beacon mode: the
    # bookmarklet's onerror then falls back to navigating here, where the user
    # actually sees the message instead of it vanishing into a broken <img>.
    push_key = cfg_get("api", "push_key", "").strip()
    if not push_key or key != push_key:
        return "Unauthorized — re-drag the bookmarklet from Settings", 403
    if not url:
        return "Missing url", 400

    # **A beacon is answered BEFORE the capture, not after**, and the reason is in a live
    # log. The bookmarklet gives the beacon 6 seconds; this server, mid-ingest, took 38:
    #
    #   20:36:24  beacon issued (its own &t= cache-buster says so)
    #   ~20:36:30 the 6s deadline fires -> window.open is blocked, because the fallback
    #             runs from a setTimeout and has no user gesture, so it falls through to
    #             location.href and NAVIGATES THE ARTICLE TAB here
    #   20:36:52  POST /chat/send -> 200 in 38290ms
    #   20:37:01  autolink: linked 49 title(s) (44.4s, 15688 titles checked)
    #   20:37:02  both /save requests finally answer: beacon 200, navigation 302
    #
    # Reported as "it loads a blank page pointing at lobotomy, then eventually snaps back
    # to the actual article" — that blank page is the navigation, and the snap back is its
    # redirect. The two racing requests also saved the article twice.
    #
    # Nothing is lost by answering first: a beacon's reply is a 1x1 GIF, so `msg` was
    # never visible in this mode. The capture runs in a thread, and the deadline is off
    # the critical path entirely — the browser's half of this cannot be fixed from here,
    # because the bookmarklet is already installed in people's browsers.
    if beacon:
        def _bg(_u=url, _t=title):
            try:
                _capture_article(_u, title=_t, source="bookmarklet")
            except Exception:
                log.exception("bookmarklet save failed for %s", _u)
        # Named so it is joinable from outside: the capture outlives the request, and a
        # test that lets it outlive its temp wiki as well writes into the REAL raw/ —
        # after the harness's own exit check, so nothing objects. It did, five times.
        threading.Thread(target=_bg, daemon=True, name=_BEACON_THREAD).start()
        return _beacon_ok()

    res = _capture_article(url, title=title, source="bookmarklet")
    if res.get("error"):
        return res["error"], 400
    if res.get("refetched"):
        return _save_done(beacon, close, url, "Already saved — retrying the fetch")
    if res.get("duplicate"):
        return _save_done(beacon, close, url, "Already saved")
    return _save_done(beacon, close, url, "Saved to Lobotomy")


@app.route("/api/lookup", methods=["POST", "OPTIONS"])
def api_lookup():
    """
    What does this wiki already know about the things in this text?

    Auth: Authorization: Bearer <lookup_key>   (mcp_key and curate_key also work)

    Body (JSON):
      text   string   The prose to read — an email body, a message, a draft.
      limit  int      How many pages to return (default 25).

    Returns {"matches": [{title, path, url, type, blurb, matched, names, count}, ...]}
    ordered by how often the text names each page.

    **This is the read route with the smallest answer in the system, and the key exists to
    keep it that way.** It reports page titles, paths and the one descriptive line the
    index already shows; it never returns a page body. That is what makes it safe to put
    in a credential that sits in somebody else's cloud — a Gmail add-on's Apps Script
    property — where `mcp_key` would be handing a third party read access to the whole
    wiki.

    GET is not offered, deliberately. A mail body belongs in a request body, not in a query
    string that lands in nginx's access log, in `Referer` headers and in this server's own
    slow-request line.
    """
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        resp.headers["Access-Control-Allow-Origin"]  = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        return resp

    ok, err = _api_auth(key_name="lookup_key")
    if not ok:
        return err

    data = request.get_json(silent=True) or {}
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"error": "text is required — the prose to read",
                "code": "NO_TEXT"}, 400
    try:
        limit = int(data.get("limit") or 25)
    except (TypeError, ValueError):
        return {"error": "limit must be a number", "code": "BAD_LIMIT"}, 400
    limit = max(1, min(limit, 100))

    t0 = time.time()
    try:
        out = lookup_text(text, limit=limit)
    except Exception:
        log.exception("api_lookup failed")
        return {"error": "Lookup failed — see the server log", "code": "LOOKUP_FAILED"}, 500
    out["ok"] = True
    # Logged like an MCP call and for the same reason: without a line, "the add-on never
    # called" and "it called and matched nothing" are indistinguishable. The TEXT is never
    # logged — it is somebody's mail — so the line carries its size, not its content.
    log.info("lookup: %d char(s) -> %d match(es) of %d candidate(s), %d title(s), %.0fms",
             out.get("text_chars", 0), out.get("matches_total", 0),
             out.get("candidates", 0), out.get("titles_checked", 0),
             (time.time() - t0) * 1000)
    return out


@app.route("/api/push", methods=["POST", "OPTIONS"])
def api_push():
    """
    Push an article into Lobotomy Reading.

    Auth: Authorization: Bearer <push_key>

    Body (JSON):
      url        string   URL of the article. If content is omitted, Lobotomy
                          fetches the page automatically.
      title      string   Article title. Auto-extracted if omitted.
      content    string   Full article body text. Skips the fetch if provided.
      tags       string[] Optional tag list.
      source     string   Identifier for the calling application.
      author     string   Article author.

    At least one of url or content is required.
    If only content is given, title is also required.
    """
    # CORS preflight — bookmarklet runs from foreign origins
    if request.method == "OPTIONS":
        resp = make_response("", 204)
        resp.headers["Access-Control-Allow-Origin"]  = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        return resp

    ok, err = _api_auth()
    if not ok:
        return err

    data       = request.get_json(silent=True) or {}
    # Whitespace stripped from INSIDE the url, not merely off the ends: it is written as a
    # bare `url:` scalar, so an embedded newline injects a frontmatter field. `/save`
    # already did this; this route only trimmed the ends.
    url        = _normalize_capture_url(
        re.sub(r"\s+", "", (data.get("url") or "")))
    title      = (data.get("title")   or "").strip()
    content    = (data.get("content") or "").strip()
    tags       = data.get("tags")   or []
    source     = (data.get("source") or "external-api").strip()
    author     = (data.get("author") or "").strip()

    if not isinstance(tags, list):
        tags = [str(tags)]
    tags = [str(t).strip() for t in tags if str(t).strip()]

    # Validation
    if not url and not content:
        return {"error": "Provide url, content, or both", "code": "MISSING_FIELDS"}, 400
    if not url and not title:
        return {"error": "title is required when url is not provided",
                "code": "MISSING_FIELDS"}, 400

    # A URL capture is the same work the web form and the bookmarklet do, so it goes
    # through the one implementation; this route only carries the transport, the Bearer
    # auth and this JSON shape. Every bug in this family came from the three copies.
    if url:
        res = _capture_article(url, title=title, content=content,
                               source=source or "external-api",
                           author=author, tags=tags)
        if res.get("error"):
            return {"error": res["error"], "code": "MISSING_FIELDS"}, 400
        f = res["path"]
        if res.get("duplicate"):
            try:
                meta, _ = _parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                meta = {}
            out = {
                "ok":        True,
                "duplicate": True,
                "id":        f.stem,
                "filename":  f.name,
                "title":     meta.get("title", f.stem),
                "url":       url,
                "saved":     meta.get("saved", ""),
            }
            if res.get("refetched"):
                # Additive: a caller that ignores it sees the duplicate reply it always
                # got. Re-sharing a capture that fetched nothing is how you retry it, and
                # this door used to answer "already saved" and do nothing.
                out["refetched"] = True
            return out
        return {
            "ok":           True,
            "duplicate":    False,
            "id":           f.stem,
            "filename":     f.name,
            "title":        res["title"],
            "url":          url,
            "saved":        datetime.date.today().isoformat(),
            "fetch_failed": res.get("fetch_failed", False),
        }, 201, {"Access-Control-Allow-Origin": "*"}

    # Content with no URL at all. Same call, no url — the shared capture handles it, so
    # the sanitised frontmatter and the never-overwrite naming are not written twice.
    res = _capture_article(title=title, content=content,
                           source=source or "external-api", author=author, tags=tags)
    if res.get("error"):
        return {"error": res["error"], "code": "MISSING_FIELDS"}, 400
    return {
        "ok":           True,
        "duplicate":    False,
        "id":           res["path"].stem,
        "filename":     res["path"].name,
        "title":        res["title"],
        "url":          None,
        "saved":        datetime.date.today().isoformat(),
        "fetch_failed": False,
    }, 201, {"Access-Control-Allow-Origin": "*"}


@app.route("/api/inbound-email", methods=["POST"])
def api_inbound_email():
    """
    Resend inbound email webhook — saves the email as an inbox item.

    Configure in Resend dashboard:
      Webhook URL: https://your-domain/api/inbound-email
      Signing secret: set as api.resend_webhook_secret in config.json

    The email subject becomes the article title.
    If the plain-text body contains a URL on its own line, that URL is stored
    and the page is fetched automatically (same as the browser extension).
    Otherwise the email body is stored as article content directly.

    To send an article: email your inbound address with the URL in the body,
    or forward an email with a readable body.
    """
    log.debug("Inbound email webhook received")
    webhook_secret = cfg_get("api", "resend_webhook_secret", "").strip()
    log.debug("Webhook secret configured: %s", bool(webhook_secret))

    # Verify Resend/Svix webhook signature if secret is configured
    if webhook_secret:
        try:
            import hashlib, hmac, base64, time as _time
            msg_id        = request.headers.get("svix-id", "")
            msg_timestamp = request.headers.get("svix-timestamp", "")
            msg_signature = request.headers.get("svix-signature", "")
            log.debug("Verifying webhook signature: id=%s timestamp=%s sig_present=%s",
                     msg_id[:8] if msg_id else "missing",
                     msg_timestamp,
                     bool(msg_signature))
            if not (msg_id and msg_timestamp and msg_signature):
                log.warning("Inbound email: missing webhook signature headers")
                return {"error": "Missing webhook signature headers"}, 401
            # Reject timestamps older than 5 minutes
            try:
                ts = int(msg_timestamp)
                if abs(_time.time() - ts) > 300:
                    log.warning("Inbound email: webhook timestamp too old (%s)", msg_timestamp)
                    return {"error": "Webhook timestamp too old"}, 401
            except ValueError:
                log.warning("Inbound email: invalid timestamp format")
                return {"error": "Invalid timestamp"}, 401
            signed_content = f"{msg_id}.{msg_timestamp}.{request.get_data(as_text=True)}"
            secret_bytes   = base64.b64decode(webhook_secret.removeprefix("whsec_"))
            expected       = base64.b64encode(
                hmac.new(secret_bytes, signed_content.encode(), hashlib.sha256).digest()
            ).decode()
            # svix-signature may contain multiple comma-separated "v1,<sig>" entries
            sigs = [s.split(",", 1)[1] for s in msg_signature.split(" ") if "," in s]
            if not any(hmac.compare_digest(expected, s) for s in sigs):
                log.warning("Inbound email: signature verification failed")
                return {"error": "Invalid signature"}, 401
            log.debug("Webhook signature verified successfully")
        except Exception as e:
            log.warning("Inbound email signature check failed: %s", e, exc_info=True)
            return {"error": "Signature verification error"}, 401

    payload = request.get_json(silent=True) or {}
    log.debug("Inbound email payload keys: %s", list(payload.keys()))

    # Resend wraps email fields under payload['data']
    data = payload.get("data") or payload
    log.debug("Inbound email data keys: %s", list(data.keys()) if isinstance(data, dict) else type(data).__name__)

    # Debug: log full data structure for troubleshooting (redact sensitive info)
    safe_data = {k: v for k, v in data.items() if k not in ('from', 'to', 'cc', 'bcc')}
    log.debug("Inbound email data (truncated): %s", str(safe_data)[:500])

    # Reject if a magic inbound address is configured and this email wasn't sent to it
    inbound_address = cfg_get("api", "resend_inbound_address", "").strip().lower()
    if inbound_address:
        to_raw = data.get("to") or data.get("To") or ""
        # Resend sends 'to' as a list of email addresses
        if isinstance(to_raw, list):
            to_field = " ".join(to_raw).lower()
        else:
            to_field = str(to_raw).lower()
        log.debug("Inbound address filter enabled: %s, to_field: %s", inbound_address, to_field)
        if inbound_address not in to_field:
            log.info("Inbound email filtered: not sent to configured inbound address (%s)", inbound_address)
            return {"ok": True}  # silently discard spam

    # Resend inbound email payload fields
    subject   = (data.get("subject") or data.get("Subject") or "").strip()
    from_addr = (data.get("from")    or data.get("From")    or "").strip()
    text_body = (data.get("text")    or data.get("plain")   or data.get("body") or "").strip()
    email_id  = data.get("email_id", "")

    # Resend webhook doesn't include body — fetch from API if email_id available
    if not text_body and email_id:
        log.debug("No body in webhook, fetching from Resend API using email_id: %s", email_id)
        try:
            import urllib.request
            import urllib.error
            resend_api_key = cfg_get("email", "resend_api_key", "").strip()
            if resend_api_key:
                headers = {
                    "Authorization": f"Bearer {resend_api_key}",
                    "Accept": "application/json",
                }
                req = urllib.request.Request(
                    f"https://api.resend.com/emails/{email_id}",
                    headers=headers
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    import json as _json
                    email_data = _json.loads(resp.read().decode())
                    text_body = (email_data.get("text") or "").strip()
                    if not text_body:
                        html_body = (email_data.get("html") or "").strip()
                        if html_body:
                            text_body = re.sub(r"<[^>]+>", " ", html_body)
                            text_body = re.sub(r"\s{2,}", " ", text_body).strip()
                    log.debug("Fetched from API, body_len: %d", len(text_body))
            else:
                log.warning("Inbound email has no body and no Resend API key configured")
        except Exception as e:
            log.warning("Failed to fetch email from Resend API: %s", e)

    # Fall back to HTML body with tags stripped if plain text is absent
    if not text_body:
        html_body = (data.get("html") or data.get("Html") or "").strip()
        if html_body:
            text_body = re.sub(r"<[^>]+>", " ", html_body)
            text_body = re.sub(r"\s{2,}", " ", text_body).strip()
            log.debug("Using HTML from webhook, stripped length: %d", len(text_body))

    # Log attachments info for debugging
    attachments = data.get("attachments") or []
    if attachments:
        log.debug("Email has %d attachment(s): %s", len(attachments),
                 [f"{a.get('filename', 'unknown')} ({a.get('content_type', 'unknown')})"
                  for a in (attachments if isinstance(attachments, list) else [])][:5])

    log.debug("Inbound email: subject=%s, from=%s, body_len=%d",
             subject[:60] if subject else "(empty)",
             from_addr,
             len(text_body))

    if not subject and not text_body:
        log.warning("Inbound email: rejected as empty (no subject and no body)")
        return {"error": "Empty email"}, 400

    title = subject or "Email article"

    # Look for a bare URL in the first few lines of the body
    url = ""
    body_content = text_body
    if text_body:
        for line in text_body.splitlines()[:10]:
            line = line.strip()
            if re.match(r"https?://\S+$", line):
                url = line
                log.debug("Found URL in email body: %s", url)
                break

    # Fetch the URL if found, otherwise use the text body as content
    content = ""
    if url:
        log.debug("Attempting to fetch URL content from: %s", url)
        fetched, fetch_err = _clip_fetch(url)
        if fetched:
            content = fetched
            log.debug("URL fetch succeeded, content length: %d", len(content))
            if not subject:
                for line in content.splitlines():
                    line = line.strip().lstrip("#").strip()
                    if line and not line.startswith("<"):
                        title = line[:120]
                        log.debug("Auto-extracted title from fetched content: %s", title[:60])
                        break
        else:
            log.debug("URL fetch failed (%s), using email body as content", fetch_err)
            content = text_body
    else:
        log.debug("No URL found in email body, using body as content")
        content = text_body

    # The fourth copy of this, now the same call as the other three. It had the verbatim
    # URL comparison, an unescaped `title:` built from an email SUBJECT (the one value in
    # this family a stranger picks freely), a bare `author:` from the sender address, its
    # own collision name, and a plain `dest.write_text()` that bypassed the one write
    # chokepoint: no atomic replace, no ownership inheritance.
    try:
        res = _capture_article(url, title=title, content=content, source="email",
                               author=from_addr)
    except Exception as e:
        log.error("Failed to save inbound email: %s", e, exc_info=True)
        return {"error": "Failed to save email"}, 500
    if res.get("error"):
        return {"error": res["error"]}, 400
    if res.get("duplicate"):
        log.info("Inbound email duplicate: %s (existing file: %s)", url, res["path"].name)
        return {"ok": True, "duplicate": True, "filename": res["path"].name}, 200
    log.info("Inbound email saved: %s from %s", res["path"].name, from_addr)
    return {"ok": True, "duplicate": False, "filename": res["path"].name}, 201


@app.route("/api/inbox")
def api_inbox_list():
    """
    List items currently in the inbox.

    Auth: Authorization: Bearer <push_key>

    Query params:
      limit   int    Max items to return (default 20, max 100).
      since   date   ISO date — only return items saved on or after this date.
      source  str    Filter by source application name.
    """
    ok, err = _api_auth()
    if not ok:
        return err

    limit  = min(max(int(request.args.get("limit", 20)), 1), 100)
    since  = request.args.get("since",  "").strip()
    source = request.args.get("source", "").strip()

    items = []
    inbox_dir = RAW_DIR
    if inbox_dir.is_dir():
        candidates = sorted(
            [f for f in inbox_dir.glob("*.md") if f.name != "index.md"],
            key=lambda f: -f.stat().st_mtime)
        for f in candidates:
            try:
                meta, _ = _parse_frontmatter(
                    f.read_text(encoding="utf-8", errors="replace"))
                saved = meta.get("saved", "")
                if since and saved and saved < since:
                    continue
                if source and meta.get("source", "") != source:
                    continue
                items.append({
                    "id":       f.stem,
                    "filename": f.name,
                    "title":    meta.get("title", f.stem),
                    "url":      meta.get("url")    or None,
                    "saved":    saved,
                    "source":   meta.get("source", ""),
                    "author":   meta.get("author", "") or None,
                    "tags":     meta.get("tags")   or [],
                })
                if len(items) >= limit:
                    break
            except (OSError, ValueError, KeyError) as e:
                log.debug("Skipping unreadable inbox file %s: %s", f.name, e)

    return {"ok": True, "items": items, "count": len(items)}


@app.route("/api/inbox/<path:filename>", methods=["DELETE"])
def api_inbox_delete(filename):
    """
    Delete an item from the inbox by filename.

    Auth: Authorization: Bearer <push_key>

    Only non-archived items in raw/ can be deleted this way.
    """
    ok, err = _api_auth()
    if not ok:
        return err

    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid filename", "code": "INVALID_PATH"}, 400

    if not p.exists():
        return {"error": "Item not found", "code": "NOT_FOUND"}, 404

    p.unlink()
    return {"ok": True, "deleted": filename}


@app.route("/inbox/clip")
@require_login
def inbox_clip():
    """
    Browser bookmarklet / iOS Shortcut endpoint.
    GET /inbox/clip?url=...&title=...
    Fetches the article, saves full content as .md (falls back to .url if fetch fails).
    Returns a lightweight dark-mode confirmation page.
    """
    url   = _normalize_capture_url(request.args.get("url", "").strip())
    title = request.args.get("title", "").strip()
    if not url:
        return "Missing url parameter", 400

    display_title = title or url

    # A FIFTH copy of the capture lived here, with the same four defects as the others —
    # no duplicate check at all, `title: "{…}"` interpolated unescaped, its own
    # epoch-suffixed collision name, and `dest.write_text()` instead of the one write
    # chokepoint. It goes through the shared capture now like every other door.
    #
    # **What is NOT changed here is the synchronous fetch below**, and it deserves naming:
    # this is the only door that fetches the article INSIDE the request, because its whole
    # contract is to report whether the full text arrived and offer a "Read now" link. A
    # foreign site that accepts the connection and then trickles can hold this request far
    # past `_clip_fetch`'s 15-second socket timeout, which no amount of server-side
    # efficiency fixes — every other door hands the fetch to a thread and answers at once.
    # Turning this one into a background fetch would change what the page can honestly
    # say, so it is a decision rather than a repair.
    text, fetch_err = _clip_fetch(url)
    read_url = None

    if text:
        res = _capture_article(url, title=display_title, content=text, source="clip")
        if res.get("error"):
            return res["error"], 400
        base_name = res["path"].name
        read_url = url_for("inbox_read", filename=base_name)
        status_msg = ("Already saved" if res.get("duplicate")
                      else "Saved with full content")
    else:
        res = _capture_article(url, title=display_title, source="clip")
        if res.get("error"):
            return res["error"], 400
        read_url = url_for("inbox_read", filename=res["path"].name)
        status_msg = (f"URL saved — offline reading unavailable "
                      f"({fetch_err or 'fetch failed'})")

    inbox_url = url_for("inbox")
    read_link = f'<a href="{read_url}">Read now</a>' if read_url else ""
    return f"""<!doctype html>
<html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
  body{{font-family:-apple-system,sans-serif;background:#000;color:#f2f2f7;
       display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;box-sizing:border-box}}
  .card{{background:#1c1c1e;border-radius:16px;padding:28px 24px;max-width:340px;width:100%;text-align:center}}
  h1{{font-size:22px;margin:0 0 6px}}
  .sub{{color:#8e8e93;font-size:13px;margin:0 0 20px;word-break:break-word}}
  a{{display:block;text-decoration:none;border-radius:10px;padding:12px;
     font-weight:600;font-size:16px;margin-bottom:10px}}
  .pri{{background:#0a84ff;color:#fff}}
  .sec{{background:#2c2c2e;color:#f2f2f7}}
</style></head>
<body><div class="card">
  <h1>Saved</h1>
  <p class="sub">{display_title[:80]}</p>
  {read_link}
  <a class="pri" href="{inbox_url}">Reading</a>
  <a class="sec" href="javascript:window.close()">Close</a>
</div>
<script>
setTimeout(()=>window.close(),2000)
</script>
</body></html>"""


@app.route("/inbox/read/<path:filename>")
@require_login
def inbox_read(filename):
    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    import markdown as _md
    text = p.read_text(encoding="utf-8", errors="replace")
    meta, body = _parse_frontmatter(text)
    body_html = _md.markdown(body, extensions=["extra", "nl2br"])
    return render_template(
        "reader.html",
        title     = meta.get("title", p.stem),
        url       = meta.get("url", ""),
        saved     = meta.get("saved", ""),
        body_html = body_html,
        filename  = filename,
    )


def _new_inbox_item(path):
    """The row for an article that was just saved, for the reply to the save itself.

    Reported as *"when I add an article, it doesn't show up in the list for a while"*.
    The browser used to learn what it had just saved by asking `/inbox/list` — a second
    round trip that re-reads every file in `raw/` to describe the one file this request
    already has in its hand. Behind a running ingest that is the difference between a row
    appearing at once and a row appearing whenever the convoy clears.

    **A brand-new capture cannot be in flight and cannot be wikified**, so neither the
    queue nor the source-page map is consulted — the empty dict and the raising callable
    say that out loud rather than quietly answering "no". A failure here must not fail the
    save: the article is on disk, and the next poll draws the row.
    """
    def _never():                       # pragma: no cover - guarded by `wikified` above
        raise AssertionError("a newly captured article cannot already be wikified")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        fm, body = _parse_frontmatter(text)
        return _inbox_item(path, text, fm, body, {}, _never)
    except Exception:
        log.exception("could not build the row for %s", path)
        return None


#: One paste should not be able to open hundreds of sockets. `_fetch_and_patch` spawns a
#: thread per capture, so an unbounded batch fans out one concurrent fetch per URL — at
#: one site, each with a 15-second socket timeout. Fifty is far past any real paste and
#: still bounded; the rest are reported rather than silently dropped.
_MAX_URL_BATCH = 50

_BARE_URL_LINE = re.compile(r"^https?://\S+$")


def _split_url_batch(content: str):
    """The URLs in `content`, but ONLY if the paste is nothing else. Else None.

    **Every non-blank line must be a bare URL**, and there must be at least two. That
    strictness is the whole safety argument: an article that merely CONTAINS a line with
    a URL on it must never be split into pieces, because the thing this route must never
    do is destroy a paste — the lesson `/inbox/add` already paid for three times over.
    One URL is not a batch; it is the existing single-URL path, unchanged.
    """
    lines = [l.strip() for l in (content or "").splitlines()]
    urls = [l for l in lines if l]
    if len(urls) < 2 or not all(_BARE_URL_LINE.match(l) for l in urls):
        return None
    # Order preserved, exact repeats within the one paste collapsed — pasting the same
    # link twice is a slip, and `_capture_article` would report the second as a duplicate
    # of the first anyway, which reads as an error rather than as nothing happening.
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _add_url_batch(urls):
    """Capture each URL, and report per URL rather than as one verdict.

    A batch has three outcomes at once — saved, already here, failed — and collapsing
    them into one message is how twenty links become "ok" while three of them went
    nowhere. Each is captured through `_capture_article`, so a batch gets the same
    duplicate check, the same `_unique_raw_name` collision handling and the same single
    write chokepoint as every other door.
    """
    over = urls[_MAX_URL_BATCH:]
    urls = urls[:_MAX_URL_BATCH]
    items, duplicates, failed = [], [], []
    for u in urls:
        try:
            res = _capture_article(u, source="manual")
        except Exception as e:                      # one bad URL must not lose the rest
            log.exception("batch add failed for %s", u)
            failed.append({"url": u, "error": str(e)})
            continue
        if res.get("error"):
            failed.append({"url": u, "error": res["error"]})
        elif res.get("duplicate"):
            duplicates.append({"url": u, "title": res.get("title") or u,
                               "filename": res["path"].name,
                               "wikified": res.get("wikified", False)})
        else:
            row = _new_inbox_item(res["path"])
            if row:
                items.append(row)
    for u in over:
        failed.append({"url": u, "error": f"over the {_MAX_URL_BATCH}-link limit for one paste"})
    log.info("inbox/add batch: %d saved, %d already here, %d failed",
             len(items), len(duplicates), len(failed))
    return {"ok": True, "batch": True, "added": len(items), "items": items,
            "duplicates": duplicates, "failed": failed}


@app.route("/inbox/add", methods=["POST"])
@require_login
def inbox_add():
    data    = request.get_json(silent=True) or {}
    content = str(data.get("content") or "").strip()
    # Text copied out of a site that renders its copy from embedded JSON carries `’`
    # as six literal characters, and a paste is the one capture with no fetch to clean it:
    # `_clip_fetch` never runs. Done before the slug is derived, so the filename comes from
    # the words rather than from an escape.
    content = _decode_stray_escapes(content)[0]
    name    = str(data.get("filename") or "").strip()
    if not content:
        return {"error": "Empty content"}, 400
    if name:
        # A filename longer than the filesystem allows (255 bytes) made the write raise
        # ENAMETOOLONG, which surfaced as a bare 500. Keep the extension, trim the stem.
        stem, dot, ext = name.rpartition(".")
        if not dot or len(ext) > 10:
            stem, ext = name, ""
        name = stem[:100] + ("." + ext if ext else "")
    # A paste that is NOTHING BUT URLs is a batch of articles, not one note.
    # Asked for by someone reading the NYT app on a phone: *"the share sheet is like 3
    # clicks, with a big slow step, away"*. There is no API for a NYT saved list, so the
    # cheap phone-side move is Copy Link (instant, native, no Shortcut launch) into a
    # running note, and then one paste here — which until now produced a single junk item
    # whose title was the first 60 characters of a URL.
    #
    # An explicit filename opts OUT: naming one file and handing over twenty URLs is
    # ambiguous, and the unambiguous reading is "this is one item".
    batch = None if name else _split_url_batch(content)
    if batch:
        return _add_url_batch(batch)
    # If the content is just a bare URL, save immediately and fetch in background
    is_url = content.startswith("http") and "\n" not in content and " " not in content.strip()
    if is_url:
        # The same capture the bookmarklet and the Shortcut perform. What is left here is
        # this route's own business: the session auth, the JSON shape, and the caller's
        # optional filename.
        res = _capture_article(content, source="manual", filename=name)
        if res.get("error"):
            return {"error": res["error"]}, 400
        if res.get("duplicate"):
            out = {"ok": True, "duplicate": True, "filename": res["path"].name,
                   "wikified": res.get("wikified", False), "title": res["title"]}
            if res.get("refetched"):
                out["refetched"] = True
            return out
        return {"ok": True, "filename": res["path"].name,
                "fetch_failed": res.get("fetch_failed", True),
                "item": _new_inbox_item(res["path"])}
    # Pasted text. The same article pasted twice is a duplicate and is reported rather
    # than written again; a DIFFERENT article whose slug collides gets its own filename.
    _dup = _find_existing_capture(content=content)
    if _dup:
        _f, _fm, _ = _dup
        _wikified = str(_fm.get("wikified", "")).strip().lower() in ("true", "1", "yes")
        log.info("inbox/add: identical text is already in the reading list as %s", _f.name)
        return {"ok": True, "duplicate": True, "filename": _f.name,
                "wikified": _wikified,
                "title": (_fm.get("title") or _f.name).strip().strip('"\'')}
    if not name:
        slug = re.sub(r"[^a-z0-9]+", "-", content[:60].lower()).strip("-")
        # An empty slug made the filename ".txt" — a DOTFILE, which the listing skips, so
        # the story saved successfully and then was nowhere to be seen. Content that opens
        # with punctuation or a non-Latin script is enough to produce it.
        # `now` above is bound only in the URL branch; this one needs its own.
        _stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{slug or 'note-' + _stamp}.txt"
    # Never overwrite. Two different articles from one site share 151 characters of
    # chrome before the headline, and the slug is built from the first 60.
    name = _unique_raw_name(name)
    dest = RAW_DIR / name
    # Through _atomic_write like every other write: raw/ sits beside a server running as
    # another user, and a plain write_text here inherits none of the ownership handling.
    _atomic_write(dest, content)
    return {"ok": True, "filename": dest.name, "item": _new_inbox_item(dest)}


@app.route("/inbox/delete", methods=["POST"])
@require_login
def inbox_delete():
    data = request.get_json(silent=True) or {}
    name = (data.get("filename") or "").strip()
    if not name:
        return {"error": "No filename"}, 400
    p = RAW_DIR / name
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if p.exists():
        p.unlink()
    return {"ok": True}


def _ingest_job(filename: str):
    """Everything needed to queue one article's ingest, or None if it cannot be read.

    Hoisted out of `inbox_process_all` so **the route and the restart-resume path build an
    ingest exactly one way.** Two copies of this would drift on the first change to the
    prompt or the wikified-marking, and the resume path is the one nobody watches.

    Returns `(history, setup, on_done)`. The caller owns the `submit` and the dedupe key,
    because what to do about a duplicate differs: the route reports it, a resume ignores it.
    """
    import re as _re
    import agent as _agent

    inbox_path = RAW_DIR / Path(filename).name
    try:
        file_content = inbox_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        log.warning("ingest job: cannot read %s: %s", filename, e)
        return None

    inbox_path_str = str(inbox_path.resolve().relative_to(REPO_ROOT.resolve()))
    inbox_url = ""
    stripped = file_content.strip()
    if stripped.startswith("http") and "\n" not in stripped:
        inbox_url = stripped
    else:
        _m = _re.search(r'^url:\s*["\']?([^\s"\'\n]+)', file_content, _re.MULTILINE)
        if _m:
            inbox_url = _m.group(1).strip()

    # Bound as DEFAULTS. Thirty of these are built in one loop, and late binding would
    # hand every job the LAST article's session — invisible until you read the pages it
    # wrote.
    def _setup(_p=inbox_path_str, _u=inbox_url):
        _agent.init_session(inbox_path=_p, inbox_url=_u)

    history = [
        {"role": "user",      "content": orientation_message()},
        {"role": "assistant", "content": "Oriented. Ready."},
        {"role": "user",      "content": (
            f'Ingest raw/{inbox_path.name}.\n\n'
            f'The complete contents of that file are below — this is the whole source. '
            f'That satisfies Step 2: do NOT call read_file on it, go straight to Step 3.\n\n'
            f'<file path="raw/{inbox_path.name}">\n{file_content}\n</file>'
        )},
    ]

    def on_done(messages, _fname=filename):
        save_history(messages, source="inbox")
        ingested = any(
            isinstance(m.get("content"), str) and m["content"].startswith("__ingested__:1")
            for m in messages
            if m.get("role") == "system"
        )
        if ingested:
            raw_path = RAW_DIR / Path(_fname).name
            try:
                raw_fm, _ = _parse_frontmatter(raw_path.read_text(encoding="utf-8", errors="replace"))
                if raw_fm.get("fetch_failed"):
                    log.warning("ingest job: refusing to mark wikified — fetch_failed=true in %s", _fname)
                    ingested = False
            except Exception:
                pass
        if ingested:
            _mark_inbox_wikified(_fname)
            log.info("ingest job: marked wikified %s", _fname)
        else:
            log.warning("ingest job: no __ingested__:1 for %s — not marking wikified", _fname)

    return history, _setup, on_done


@app.route("/inbox/process-all", methods=["POST"])
@require_login
def inbox_process_all():
    """Queue every unprocessed inbox item at once.

    **It used to submit them ONE AT A TIME**, chained: `_submit_item` queued item 0 and
    only item 0, and the next was submitted from that job's `on_done`. Reported as *"the
    wikify all button doesn't seem to tie into the work queue? The number didn't go up in
    the q"* — and the number was right. `JobQueue.status()` reports `self._q.qsize()`, the
    badge in `base.html` renders it as "N articles queued", and with one job running and
    nothing behind it that is 0 for the whole batch. Worse, the route **answered
    `{"queued": len(unprocessed)}`** — it claimed to have queued thirty articles having
    queued one.

    The chain bought nothing. The queue has a single worker, so N queued jobs run in
    exactly the same order, one at a time, as N chained ones. What it cost:

      * **The backlog was invisible**, which is the report.
      * **A cancelled job killed the rest of the batch.** `_worker` calls `on_done` only
        `if on_done and not cancelled`, so cancelling one item meant the chain's next link
        was never submitted — the remaining items were silently dropped.
      * **And `_batch_running` stuck True forever**, because it was cleared at the END of
        the chain. Every later click answered `409 A batch is already running` until the
        server was restarted. One cancel disabled the feature.

    `_batch_running` is gone rather than fixed. **The per-item dedupe key already prevents
    double submission** — a second click finds every item in flight and queues nothing —
    so the flag was a second mechanism answering a question `submit(key=…)` had already
    answered, with a failure mode of its own. A second click now reports what is already
    running instead of refusing, which is the same choice `submit` makes: clicking twice
    should show you the run that is happening (principle 4).
    """
    unprocessed = [
        item for item in list_inbox()
        if not item.get("wikified") and not item.get("archived")
    ]
    if not unprocessed:
        return {"queued": 0}

    client, model, error = get_client_and_model()
    if error:
        return {"error": error}, 503

    queued: list = []
    already: list = []
    unreadable: list = []

    for item in unprocessed:
        filename = item["filename"]
        built = _ingest_job(filename)
        if built is None:
            unreadable.append(filename)
            continue
        history, setup, on_done = built

        job_id, duplicate = job_queue.submit(
            client, model, history, system_prompt(), on_done=on_done, setup=setup,
            key=f"ingest:{Path(filename).name}")
        if duplicate:
            log.info("inbox/process-all: %s is already being ingested as job %s — skipping",
                     filename, job_id)
            already.append(filename)
            continue
        queued.append(filename)
        log.info("inbox/process-all: queued %s as job %s", filename, job_id)

    log.info("inbox/process-all: queued %d, %d already in flight, %d unreadable",
             len(queued), len(already), len(unreadable))
    return {"queued": len(queued), "already_running": len(already),
            "unreadable": len(unreadable)}


def _tidy_for_reading(body: str) -> str:
    """Reading-view whitespace only. Never written back to disk.

    Three things, each the smallest change that fixes a visible fault:

      * **Trailing spaces go**, which also turns a whitespace-only line into an empty one.
        That is what lets the blank-run collapse below see it at all — and two trailing
        spaces are a markdown hard line break, so they were adding <br>s nobody typed.
      * **Runs of blank lines collapse to one.** Markdown already renders 2 or 20 blank
        lines as the same paragraph break, so this changes no output by itself; it is here
        so the text the reader works from matches what it looks like.
      * **Leading indentation is left alone.** An indented line with content is a code
        block, and flattening those to fix spacing would be the worse fault.
    """
    body = re.sub(r"[ \t]+(?=\n)|[ \t]+$", "", body or "")
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


@app.route("/inbox/view/<path:filename>")
@require_login
def inbox_view(filename):
    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    content = p.read_text(encoding="utf-8", errors="replace")
    # For .url files, expose the URL separately so the UI can open it
    if p.suffix == ".url":
        url_line = next((l for l in content.splitlines() if l.startswith("URL:")), "")
        url = url_line[4:].strip()
        return {"content": content, "url": url}
    # Strip YAML frontmatter before returning to the inline reader
    import markdown as _md
    meta, body = _parse_frontmatter(content)
    source_url = meta.get("url", "") or None
    # Tidy for DISPLAY only — the file on disk is untouched. Everything already captured
    # carries the blank-looking lines the fetcher used to produce, and a pasted article
    # brings its own, so cleaning at render is what fixes the items already in the list.
    body = _tidy_for_reading(body)
    # Same display-only treatment for a literal `’` left in the capture by a site that
    # renders its copy out of embedded JSON. The reader shows the article, so a sentence
    # reading `Trump’s plan` is the version of this bug you actually sit and read.
    body = _decode_stray_escapes(body)[0]
    html = _md.markdown(body, extensions=["extra", "nl2br"]) if body else ""
    return {"content": body, "html": html, "url": source_url}


@app.route("/inbox/debug-fetch")
@require_login
def inbox_debug_fetch():
    """Debug endpoint: test what _clip_fetch returns for a URL."""
    url = request.args.get("url", "").strip()
    if not url:
        return {"error": "Missing url parameter"}, 400
    text, err = _clip_fetch(url)
    return {
        "url": url,
        "success": text is not None,
        "error": err,
        "text_length": len(text) if text else 0,
        "text_preview": (text[:200] if text else "") if text and not text.startswith('�') else "[binary or error]",
        "starts_with_gzip": text.startswith('\x1f\x8b') if text else False,
    }


@app.route("/inbox/archive", methods=["POST"])
@require_login
def inbox_archive():
    data = request.get_json(silent=True) or {}
    name = (data.get("filename") or "").strip()
    if not name:
        return {"error": "No filename"}, 400
    src = RAW_DIR / name
    try:
        src.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if not src.exists():
        return {"error": "File not found"}, 404
    try:
        import json as _json
        text = src.read_text(encoding="utf-8", errors="replace")
        fm, body = _parse_frontmatter(text)
        fm["archived"] = True
        fm_lines = ["---"]
        for k, v in fm.items():
            if isinstance(v, list):
                fm_lines.append(f"{k}: {_json.dumps(v)}")
            elif isinstance(v, bool):
                fm_lines.append(f"{k}: {'true' if v else 'false'}")
            else:
                sv = str(v)
                fm_lines.append(f"{k}: {_json.dumps(sv) if (chr(34) in sv or ':' in sv) else sv}")
        fm_lines.append("---")
        src.write_text("\n".join(fm_lines) + "\n" + body, encoding="utf-8", errors="replace")
        # No _rebuild_index here. Archiving flips one boolean in one raw file's
        # frontmatter, and raw/index.md does not show archived state — the rebuild it used
        # to trigger reread all ~7,400 wiki pages and ~1,600 raw files to produce a
        # byte-identical file, several seconds, inside the request.
    except Exception as e:
        log.error("inbox_archive failed for %s: %s", name, e)
        return {"error": str(e)}, 500
    return {"ok": True}


@app.route("/inbox/unarchive", methods=["POST"])
@require_login
def inbox_unarchive():
    import json as _json
    data = request.get_json(silent=True) or {}
    name = (data.get("filename") or "").strip()
    if not name:
        return {"error": "No filename"}, 400
    p = RAW_DIR / name
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if not p.exists():
        return {"error": "File not found"}, 404
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
        fm, body = _parse_frontmatter(text)
        fm.pop("archived", None)
        fm_lines = ["---"]
        for k, v in fm.items():
            if isinstance(v, list):
                fm_lines.append(f"{k}: {_json.dumps(v)}")
            elif isinstance(v, bool):
                fm_lines.append(f"{k}: {'true' if v else 'false'}")
            else:
                sv = str(v)
                fm_lines.append(f"{k}: {_json.dumps(sv) if (chr(34) in sv or ':' in sv) else sv}")
        fm_lines.append("---")
        p.write_text("\n".join(fm_lines) + "\n" + body, encoding="utf-8", errors="replace")
        # Same as archiving: nothing the index renders has changed.
    except Exception as e:
        log.error("inbox_unarchive failed for %s: %s", name, e)
        return {"error": str(e)}, 500
    return {"ok": True}


@app.route("/inbox/mark-wikified", methods=["POST"])
@require_login
def inbox_mark_wikified():
    data = request.get_json(silent=True) or {}
    name = (data.get("filename") or "").strip()
    if not name:
        return {"error": "No filename"}, 400
    p = RAW_DIR / name
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if not p.exists():
        return {"error": "File not found"}, 404
    _mark_inbox_wikified(name)
    # Find the matching wiki/sources/ page to return a direct link
    # First check if wiki_page was stamped directly into the raw file's frontmatter
    wiki_path = ""
    try:
        fm, _ = _parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        wiki_path = fm.get("wiki_page", "")
    except Exception:
        pass
    if not wiki_path:
        raw_rel = f"raw/{name}"
        for wf in (WIKI_DIR / "sources").glob("*.md") if (WIKI_DIR / "sources").is_dir() else []:
            try:
                wm, _ = _parse_frontmatter(wf.read_text(encoding="utf-8", errors="replace"))
                if wm.get("raw_source") == raw_rel:
                    wiki_path = str(wf.relative_to(WIKI_DIR))
                    break
            except Exception:
                pass
    return {"ok": True, "wiki_path": wiki_path}

@app.route("/wiki/debug-sources")
@require_login
def debug_sources():
    """Debug endpoint: shows raw/ state and how wiki/sources/ pages would match."""
    raw_sources_dir = RAW_DIR
    wiki_sources_dir = WIKI_DIR / "sources"

    raw_files = []
    if raw_sources_dir.is_dir():
        for f in sorted(raw_sources_dir.iterdir()):
            if f.is_file() and not f.name.startswith(".") and f.name != "index.md":
                try:
                    meta, _ = _parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
                    raw_files.append({"name": f.name, "stem": f.stem, "url": meta.get("url", ""),
                                      "wikified": bool(meta.get("wikified"))})
                except Exception as e:
                    raw_files.append({"name": f.name, "stem": f.stem, "url": f"[error: {e}]",
                                      "wikified": False})

    wiki_pages = []
    if wiki_sources_dir.is_dir():
        for f in sorted(wiki_sources_dir.glob("*.md")):
            try:
                meta, _ = _parse_frontmatter(f.read_text(encoding="utf-8", errors="replace"))
                wiki_url = meta.get("url", "").strip()
                matched = None
                for r in raw_files:
                    if wiki_url and r["url"].strip() == wiki_url:
                        matched = f"url:{r['name']}"
                        break
                if not matched:
                    for r in raw_files:
                        if r["stem"] == f.stem:
                            matched = f"stem:{r['name']}"
                            break
                wiki_pages.append({"name": f.name, "url": wiki_url, "matched_raw": matched})
            except Exception as e:
                wiki_pages.append({"name": f.name, "url": "", "matched_raw": f"[error: {e}]"})

    return {
        "raw_dir_exists": raw_sources_dir.is_dir(),
        "raw_dir_path": str(raw_sources_dir),
        "raw_files": raw_files,
        "wiki_sources_dir_exists": wiki_sources_dir.is_dir(),
        "wiki_pages": wiki_pages,
    }


@app.route("/raw/<path:filename>")
@require_login
def raw_source_file(filename):
    p = RAW_DIR / filename
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        abort(404)
    if not p.exists():
        abort(404)
    return send_file(p, mimetype="text/plain; charset=utf-8", as_attachment=False)


@app.route("/inbox/edit", methods=["POST"])
@require_login
def inbox_edit():
    data    = request.get_json(silent=True) or {}
    name    = (data.get("filename") or "").strip()
    content = (data.get("content")  or "").strip()
    if not name:
        return {"error": "No filename"}, 400
    p = RAW_DIR / name
    try:
        p.resolve().relative_to(RAW_DIR.resolve())
    except ValueError:
        return {"error": "Invalid path"}, 400
    if not p.exists():
        return {"error": "File not found"}, 404
    try:
        return _inbox_edit_write(p, content)
    except OSError as e:
        # These writes do NOT go through agent._atomic_write — raw/ is outside the wiki —
        # so they get none of its ownership handling, and this project's standing hazard is
        # a file left root-owned by a maintenance tool run beside a server running as
        # another user. That surfaces as a bare 500 with the cause only in the traceback.
        # Name the file, the errno and the likeliest fix, since the user can act on all
        # three and "the server hit an error" tells them nothing.
        log.error("inbox_edit: cannot write %s: %s", p, e)
        return {"error": (f"Could not write raw/{p.name}: {e.strerror or e}. The server "
                          f"process may not own that file — check its owner and mode "
                          f"against the user the server runs as, which is the usual cause "
                          f"after a maintenance tool was run as root."),
                "path": f"raw/{p.name}", "errno": e.errno}, 500


def _inbox_edit_write(p, content):
    if p.suffix == ".md":
        existing = p.read_text(encoding="utf-8", errors="replace")
        # Preserve the frontmatter block, replace only the body
        m = re.match(r'^---\n.*?\n---\n', existing, re.DOTALL)
        if m:
            fm_block = existing[:m.end()]
            # If user pasted content, clear fetch_failed and reset wikified
            if content.strip():
                fm_block = re.sub(r'^fetch_failed:.*\n', '', fm_block, flags=re.MULTILINE)
                fm_block = re.sub(r'^wikified:.*\n', 'wikified: false\n', fm_block, flags=re.MULTILINE)
            p.write_text(fm_block + "\n" + content, encoding="utf-8", errors="replace")
        else:
            p.write_text(content, encoding="utf-8", errors="replace")
    elif p.suffix == ".url":
        # User pasted article text into a URL-only item — promote to .md with frontmatter
        existing = p.read_text(encoding="utf-8", errors="replace")
        lines = [l.strip() for l in existing.splitlines() if l.strip()]
        title = lines[0] if lines else p.stem
        url_line = next((l for l in lines if l.startswith("URL:")), "")
        url_val = url_line[4:].strip() if url_line else ""
        today = datetime.date.today().isoformat()
        md_name = p.stem + ".md"
        md_path = p.parent / md_name
        # Through fm_quote, not interpolated into "{...}". A headline carrying a
        # quote — and news headlines do — otherwise writes invalid YAML, which the
        # frontmatter readers then disagree about: the documented create_file defect,
        # in a second place.
        fm = f'---\ntitle: {fm_quote(title)}\n'
        if url_val:
            fm += f'url: {url_val}\n'
        fm += f'saved: {today}\n---\n\n'
        md_path.write_text(fm + content, encoding="utf-8", errors="replace")
        p.unlink()
        return {"ok": True, "filename": md_name}
    else:
        p.write_text(content, encoding="utf-8", errors="replace")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Blog routes
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

job_queue = JobQueue(WIKI_DIR / ".jobs")


def _resume_ingest(key: str):
    """Rebuild one interrupted ingest from its dedupe key, for `resume_pending`.

    The key is `ingest:<raw filename>` and that is all the queue persisted, which is the
    whole point: the history, the setup and the on_done come from `_ingest_job`, the same
    builder the route uses, so a resumed job and a freshly queued one cannot differ.

    Returns None — dropping the job — when the article has since been wikified, archived
    or deleted, because re-running it would spend ~40 minutes re-folding a source already
    in the wiki.
    """
    if not key.startswith("ingest:"):
        return None                       # a chat turn is not resumable
    name = key.split(":", 1)[1]
    raw = RAW_DIR / Path(name).name
    if not raw.is_file():
        return None
    try:
        fm, _ = _parse_frontmatter(raw.read_text(encoding="utf-8", errors="replace"))
        if fm.get("wikified") or fm.get("archived"):
            return None
    except Exception:
        return None
    client, model, error = get_client_and_model()
    if error:
        log.warning("resume: no LLM client available (%s) — not resuming %s", error, key)
        return None
    built = _ingest_job(name)
    if built is None:
        return None
    history, setup, on_done = built
    return client, model, history, system_prompt(), on_done, setup


def _migrate_raw_subdirs() -> None:
    """One-time migration: move files from raw/inbox/ and raw/sources/ into raw/."""
    for subdir_name in ("inbox", "sources"):
        subdir = RAW_DIR / subdir_name
        if not subdir.is_dir():
            continue
        moved = 0
        for f in list(subdir.iterdir()):
            if not f.is_file():
                continue
            dest = RAW_DIR / f.name
            if dest.exists():
                import time as _t
                dest = RAW_DIR / f"{f.stem}-migrated-{int(_t.time())}{f.suffix}"
            f.rename(dest)
            moved += 1
            log.info("Migration: moved %s/%s -> raw/%s", subdir_name, f.name, dest.name)
        if moved > 0:
            log.info("Migration: moved %d files from raw/%s/ to raw/", moved, subdir_name)
        try:
            subdir.rmdir()
            log.info("Migration: removed empty raw/%s/", subdir_name)
        except OSError:
            log.warning("Migration: raw/%s/ not empty after migration, leaving it", subdir_name)


#: Memoised `deployed_version()`. It is read at startup for the log, and now on every MCP
#: handshake for `serverInfo.version` — and its fallback runs `git log` in a subprocess with
#: a 5-second timeout, which must never sit on a request path. The answer cannot change
#: while the process lives: deploy.sh rewrites `.version` and then the server is restarted.
_DEPLOYED_VERSION: "str | None" = None


def deployed_version_cached() -> str:
    """`deployed_version()`, computed once per process. Use this from a request handler."""
    global _DEPLOYED_VERSION
    if _DEPLOYED_VERSION is None:
        _DEPLOYED_VERSION = deployed_version()
    return _DEPLOYED_VERSION


def deployed_version() -> str:
    """What code this server is running, for the log at startup.

    Answering "is my fix deployed?" from the server's own log rather than by inferring it
    from behaviour. deploy.sh writes .version into the jail after the rsync; the repo's
    own .git is excluded from what ships, so git is not available to ask there. Falls back
    to the local git checkout when running from a development clone, and says plainly when
    it knows neither.
    """
    vf = REPO_ROOT / ".version"
    try:
        if vf.is_file():
            return vf.read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        pass
    try:
        import subprocess
        out = subprocess.run(["git", "-C", str(REPO_ROOT), "log", "-1",
                              "--format=%h %cd %s", "--date=short"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip() + " (git checkout)"
    except Exception:                                   # noqa: BLE001 - never block startup
        pass
    return "unknown (no .version file and no git checkout)"


if __name__ == "__main__":
    host = cfg_get("server", "host", "127.0.0.1")
    port = cfg_int("server", "port", default=8080)

    _migrate_raw_subdirs()

    issues = validate_config()
    for level, msg in issues:
        prefix = "ERROR" if level == "error" else "WARNING"
        # print() alone is silent under a service manager that doesn't capture stdout —
        # the same reasoning as config.py's _die(). This is the one config problem that
        # can't itself prevent logging from being configured (that already happened,
        # importing config succeeded), so there's no excuse not to log it too.
        (log.error if level == "error" else log.warning)(msg)
        print(f"[{prefix}] {msg}")

    errors = [m for l, m in issues if l == "error"]
    if errors:
        print("\nFix these errors and restart.")
        sys.exit(1)

    _healed = heal_pages()
    if _healed["pages"]:
        # The escape count is named rather than folded into "frontmatter field(s)" because
        # it is the one of these a user reported and will want to see a number for: across
        # 13,200 pages, "how many titles were carrying a literal ’" is the question,
        # and it is answerable only on the run that fixes them.
        _esc = _healed.get("escapes_decoded", 0)
        print(f"[INFO] Healed {_healed['pages']} page(s) at startup "
              f"({_healed['frontmatter']} frontmatter field(s), "
              f"{_healed['reader_urls']} reader URL(s)"
              + (f", {_esc} literal \\uXXXX escape(s)" if _esc else "") + ")")
    heal_index_if_stale()

    if not user_exists():
        print(f"[INFO] No account found. Visit http://{host}:{port}/setup to create one.")

    provider = cfg_get("llm", "provider", "openai")
    _ver = deployed_version()
    log.info("Lobotomy starting — version: %s", _ver)
    _tune_gil()
    _warn_low_disk()
    # Re-queue what was waiting when this process last stopped. A deploy is a restart, and
    # a thirty-article batch is ~20 hours of work at max_rpm 1 — it used to vanish, with
    # the reading list then correctly showing every article as idle, which reads exactly
    # like the display being wrong.
    _resumed = job_queue.resume_pending(_resume_ingest)
    if _resumed:
        print(f"re-queued {_resumed} article(s) interrupted by the last restart")
    print(f"\nLobotomy  http://{host}:{port}  (provider: {provider})")
    print(f"version: {_ver}\n")
    app.run(host=host, port=port, debug=False, threaded=True)
