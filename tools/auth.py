#!/usr/bin/env python3
"""
Single-user authentication for Lobotomy.
All state is stored as JSON files in wiki/ — no database.

Files (all gitignored):
  wiki/.user.json        Account: email, password hash, verified flag
  wiki/.tokens.json      Active verification and reset tokens
  wiki/.login_log.json   Recent login attempts (for rate limiting)

First run: no credentials needed in config.json.
Visit /setup to create your account through the web UI.
"""

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import timezone, datetime
from pathlib import Path

REPO_ROOT  = Path(__file__).resolve().parent.parent
WIKI_DIR   = REPO_ROOT / "wiki"


# **Resolved at CALL time, not bound at import, and that is a bug fix rather than a
# style.** These were three module-level constants built from WIKI_DIR, which is the
# captured-path trap CLAUDE.md documents -- except that here nothing could rebind them at
# all, so this module was the one place `TempWiki` could not reach. Two costs, and the
# second is the expensive one:
#
#   * **Any test touching settings or the account wrote the repository's REAL
#     wiki/.user.json.** Measured: a smoke test of the MCP endpoint put two API keys into
#     the developer's own account file, and the harness's exit check is what noticed.
#   * **The suite could not CREATE auth state in isolation**, so every route behind
#     `require_login` depended on a gitignored file a developer happens to have. On a
#     fresh container that was **132 failures and 9 errors** with nothing wrong with the
#     code -- recorded as 92 when first seen and growing with every test added, because
#     the count is "how many tests touch a protected route" rather than a constant.
#
# Functions rather than rebindable constants, for the reason `wiki_pages()` resolves
# WIKI_DIR at call time: there is then no second place holding a stale copy.

def _user_file() -> Path:
    return WIKI_DIR / ".user.json"


def _tokens_file() -> Path:
    return WIKI_DIR / ".tokens.json"


def _log_file() -> Path:
    return WIKI_DIR / ".login_log.json"

# ---------------------------------------------------------------------------
# JSON file helpers
# ---------------------------------------------------------------------------

def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

# ---------------------------------------------------------------------------
# Password hashing  (stdlib scrypt — no external deps)
# ---------------------------------------------------------------------------

def _hash(password: str) -> str:
    salt = os.urandom(16)
    key  = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return (salt + key).hex()


def _verify(password: str, stored_hex: str) -> bool:
    try:
        raw  = bytes.fromhex(stored_hex)
        salt, key = raw[:16], raw[16:]
        test = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(key, test)
    except (ValueError, OverflowError):
        return False

# ---------------------------------------------------------------------------
# User account  (single user, stored in wiki/.user.json)
# ---------------------------------------------------------------------------

def user_exists() -> bool:
    return _user_file().exists()


def get_user() -> dict | None:
    return _read(_user_file(), None)


def create_user(email: str, password: str) -> None:
    """Create the admin account. Raises if one already exists."""
    if user_exists():
        raise RuntimeError("Account already exists.")
    _write(_user_file(), {
        "email":      email.strip().lower(),
        "pw_hash":    _hash(password),
        "verified":   True,
        "created_at": _now_iso(),
    })
    print(f"[wiki] Account created for {email}.")


def set_verified() -> None:
    user = get_user()
    if user:
        user["verified"] = True
        _write(_user_file(), user)


def update_password(new_password: str) -> None:
    user = get_user()
    if user:
        user["pw_hash"] = _hash(new_password)
        _write(_user_file(), user)


def get_settings() -> dict:
    user = get_user() or {}
    return user.get("settings", {})


def update_settings(patch: dict) -> None:
    user = get_user()
    if user:
        settings = user.get("settings", {})
        settings.update(patch)
        user["settings"] = settings
        _write(_user_file(), user)

# ---------------------------------------------------------------------------
# Login rate limiting  (5 failures → 15-minute lockout)
# ---------------------------------------------------------------------------

_WINDOW   = 900   # 15 minutes in seconds
_MAX_FAIL = 5


def record_attempt(success: bool) -> None:
    now   = time.time()
    log   = [e for e in _read(_log_file(), []) if e["ts"] > now - _WINDOW]
    log.append({"ts": now, "ok": success})
    _write(_log_file(), log)


def is_locked_out() -> bool:
    now  = time.time()
    log  = _read(_log_file(), [])
    fail = sum(1 for e in log if not e["ok"] and e["ts"] > now - _WINDOW)
    return fail >= _MAX_FAIL


def seconds_until_unlock() -> int:
    log  = _read(_log_file(), [])
    now  = time.time()
    fail_times = [e["ts"] for e in log if not e["ok"] and e["ts"] > now - _WINDOW]
    if not fail_times:
        return 0
    return max(0, int(min(fail_times) + _WINDOW - now))

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate(email: str, password: str) -> tuple[bool, str]:
    """Returns (success, message). Caller must call record_attempt() with the result."""
    if is_locked_out():
        mins = seconds_until_unlock() // 60 + 1
        return False, f"Too many failed attempts. Try again in {mins} minute(s)."

    user = get_user()
    if not user:
        return False, "No account set up. Visit /setup to create one."

    if email.strip().lower() != user["email"]:
        return False, "Invalid email or password."

    if not _verify(password, user["pw_hash"]):
        return False, "Invalid email or password."

    if not user.get("verified"):
        return False, "Account not verified. Check your email for a verification link."

    return True, "ok"

# ---------------------------------------------------------------------------
# Tokens  (email verification + password reset, stored in wiki/.tokens.json)
# ---------------------------------------------------------------------------

def create_token(token_type: str, hours: int = 24) -> str:
    tokens = _read(_tokens_file(), {})
    tokens = {k: v for k, v in tokens.items()
              if not (v["type"] == token_type and not v["used"])}
    token = secrets.token_urlsafe(32)
    tokens[token] = {
        "type":       token_type,
        "expires_at": time.time() + hours * 3600,
        "used":       False,
    }
    _write(_tokens_file(), tokens)
    return token


def consume_token(token: str, token_type: str) -> bool:
    """Mark the token used. Returns True if valid, correct type, unexpired, and unused."""
    tokens = _read(_tokens_file(), {})
    entry  = tokens.get(token)
    if not entry:
        return False
    if entry["type"] != token_type:
        return False
    if entry["used"] or entry["expires_at"] < time.time():
        return False
    tokens[token]["used"] = True
    _write(_tokens_file(), tokens)
    return True

# ---------------------------------------------------------------------------
# Email  (Resend)
# ---------------------------------------------------------------------------

def _resend_ready() -> bool:
    from config import cfg_get
    return bool(cfg_get("email", "resend_api_key"))


def _send_email(to: str, subject: str, html: str) -> None:
    """Send via Resend API using stdlib urllib — no resend package needed."""
    import urllib.request, urllib.error
    from config import cfg_get
    data = json.dumps({
        "from":    cfg_get("email", "from_address", "onboarding@resend.dev"),
        "to":      [to],
        "subject": subject,
        "html":    html,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=data,
        headers={
            "Authorization": f"Bearer {cfg_get('email', 'resend_api_key')}",
            "Content-Type":  "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as _:
            pass
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Resend API error {e.code}: {body}")


def _base_url() -> str:
    from config import cfg_get
    return cfg_get("server", "base_url", "http://localhost:8080").rstrip("/")


def send_verification_email(email: str, token: str) -> None:
    link = f"{_base_url()}/auth/verify/{token}"
    _send_email(
        email,
        "Verify your Lobotomy account",
        (
            f"<p>Click the link below to verify your account:</p>"
            f"<p><a href='{link}'>{link}</a></p>"
            f"<p>This link expires in 24 hours.</p>"
        ),
    )


def send_reset_email(email: str, token: str) -> None:
    link = f"{_base_url()}/auth/reset/{token}"
    _send_email(
        email,
        "Reset your Lobotomy password",
        (
            f"<p>Click the link below to reset your password:</p>"
            f"<p><a href='{link}'>{link}</a></p>"
            f"<p>This link expires in 1 hour. If you didn't request this, ignore it.</p>"
        ),
    )


def maybe_send_verification() -> bool:
    if not _resend_ready():
        return False
    user = get_user()
    if not user or user.get("verified"):
        return False
    token = create_token("verify", hours=24)
    send_verification_email(user["email"], token)
    return True

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
