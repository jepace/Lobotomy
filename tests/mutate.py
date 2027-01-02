#!/usr/bin/env python3
"""Check that the test suite would actually catch a regression.

A green suite proves nothing on its own. The failure mode this project keeps hitting is a
test that passes while testing nothing — a helper tested directly while the guard that
calls it is gone, a fixture that silently pointed at the real wiki. The only way to know a
guard is protected is to break the guard and watch a test go red.

So: for each mutation below, disable one guard in agent.py, run the suite, and report
whether it noticed. Every mutation must be CAUGHT. A MISSED line names a guard that could
be deleted tomorrow without a single test objecting — which is exactly how the duplicate
heading guard and the read_file dispatch layer came to be uncovered.

agent.py is restored afterwards, including on Ctrl-C or a crash. Nothing else is touched;
this only ever writes to agent.py and only inside the repo it is run from.

    python3 tests/mutate.py            # all mutations
    python3 tests/mutate.py timeline   # only mutations whose name matches

Add a mutation whenever you add a guard. If you cannot write one that the suite catches,
the guard is untested.
"""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
AGENT = REPO / "tools" / "agent.py"
RUNNER = REPO / "tests" / "run_all.py"

# (name, find, replace) or (name, find, replace, "tools/other.py") — the guard being
# broken usually lives in agent.py, so that is the default; a fourth element names another
# file, because the maintenance tools carry guards too and a guard nothing tests is a guard
# nothing tests wherever it lives. `find` must appear exactly once in the target file, or
# the mutation is reported as STALE rather than silently skipped: an anchor that stopped
# matching means the code moved and the mutation is no longer testing what it claims.
MUTATIONS = [
    # A merge was the one operation here that could not be undone: merge_page writes the
    # SURVIVOR and never the loser, so the unlink walked past _snapshot_version entirely.
    ("provenance: a read is not refused by the write rule",
     "    if for_write:\n        _why = immutable_page_reason(p)",
     "    if True:\n        _why = immutable_page_reason(p)"),
    ("provenance: read_section asks as a reader",
     "    p, err = _section_guard(path, for_write=False)",
     "    p, err = _section_guard(path)"),
    ("provenance: a page first seen is baselined, not attributed to today's source",
     '{"k": k, "s": "" if fresh else source}',
     '{"k": k, "s": source}'),
    ("provenance: nothing is attributed without locating the passage",
     "        if revs and _live:",
     "        if revs:"),
    ("provenance: headings are stripped before keying a sentence",
     'body = re.sub(r"^#{1,6}[ \\t].*$", "", body, flags=re.MULTILINE)',
     'body = body'),
    ("cite: a source that does not exist is refused, not written",
     "        if not (WIKI_DIR / rel).is_file():",
     "        if False:"),
    ("cite: citing the same source twice does not duplicate it",
     '        if rel in existing:\n            out["already"].append(rel)',
     '        if False:\n            out["already"].append(rel)'),
    ("ratchet: a section cannot grow past what any tool can rewrite",
     "        _grown = _unlinked_len(_existing_text + \"\\n\\n\" + addition)\n        if not _section_rewritable(_grown):",
     "        _grown = _unlinked_len(_existing_text + \"\\n\\n\" + addition)\n        if False:"),
    ("ratchet: links are discounted, so the cap measures prose",
     "        _grown = _unlinked_len(_existing_text + \"\\n\\n\" + addition)",
     "        _grown = len(_existing_text + \"\\n\\n\" + addition)"),
    ("ratchet: the refusal names the tool that works at any size",
     "    moves = []\n    if _has_timeline:",
     "    moves = []\n    if False:"),
    ("duplicates: an unknown match filter is refused, never ignored",
     "    if match and match not in _DUPLICATE_MATCHES:",
     "    if False:",
     "tools/serve.py"),
    ("duplicates: the match filter actually filters",
     '        groups = [g for g in groups if g.get("match") == match]',
     "        groups = list(groups)",
     "tools/serve.py"),
    ("duplicates: groups_total counts the MATCHING groups, not every group",
     '    return {"ok": True, "groups": page,\n            "groups_total": len(groups),',
     '    return {"ok": True, "groups": page,\n            "groups_total": scanned,',
     "tools/serve.py"),
    ("duplicates: one page of groups is bounded",
     "    limit = max(1, min(limit, _MCP_MAX_DUPLICATE_GROUPS))",
     "    limit = max(1, limit)",
     "tools/serve.py"),
    ("duplicates: the paging arguments reach the route",
     '        r = client.get("/api/mcp/duplicates", match=args.get("match", ""),\n                       offset=args.get("offset", 0), limit=args.get("limit", 0))',
     '        r = client.get("/api/mcp/duplicates")',
     "tools/mcp_server.py"),
    ("create: a create needs the curate key, not the write key",
     '    ok, err = _api_auth("curate_key")\n    if not ok:\n        return err\n    data = request.get_json(silent=True) or {}\n\n    path, perr = _mcp_path(data.get("path", ""))',
     '    ok, err = _api_auth("mcp_key")\n    if not ok:\n        return err\n    data = request.get_json(silent=True) or {}\n\n    path, perr = _mcp_path(data.get("path", ""))',
     "tools/serve.py"),
    ("create: it refuses a page that already exists",
     '    if p.exists():\n        # Not an error to work around',
     '    if False:\n        # Not an error to work around',
     "tools/serve.py"),
    ("create: the directory must be one that gives a type",
     "    if not page_type:\n        return {\"error\": f\"a page goes in entities/",
     "    if False:\n        return {\"error\": f\"a page goes in entities/",
     "tools/serve.py"),
    ("create: the filename must be a slug",
     "    if not _SLUG_RE.fullmatch(p.stem):",
     "    if False:",
     "tools/serve.py"),
    ("create: an immutable destination is refused",
     "    why = immutable_page_reason(p)\n    if why:\n        return {\"error\": why, \"code\": \"IMMUTABLE\"}, 400\n    if not page_type:",
     "    why = None\n    if why:\n        return {\"error\": why, \"code\": \"IMMUTABLE\"}, 400\n    if not page_type:",
     "tools/serve.py"),
    ("create: a body cut off mid-thought is refused",
     '        why = _truncation_refusal("", page, output_budget_tokens() * 4,\n'
     '                                  bool(data.get("acknowledge_shrink")))\n'
     '        if why:',
     '        why = _truncation_refusal("", page, output_budget_tokens() * 4,\n'
     '                                  bool(data.get("acknowledge_shrink")))\n'
     '        if False:',
     "tools/serve.py"),
    ("plural: a word that only looks plural is not folded",
     "    if last.endswith(_NOT_PLURAL_ENDINGS):\n        return key",
     "    if False:\n        return key"),
    ("plural: only the last word is folded",
     "    parts = key.split()\n    last = parts[-1]",
     "    parts = key.split()\n    last = parts[0]"),
    ("plural: a plural group is labelled, not passed off as an exact one",
     '        out.append({"key": singular, "match": "plural",',
     '        out.append({"key": singular, "match": "exact",'),
    ("plural: the fold does not restate a group the exact key already found",
     "        if len(keys) < 2:\n            continue",
     "        if False:\n            continue"),
    ("plural: the ingest-time suggestion key does no stemming",
     "def _norm_title_key(name: str) -> str:",
     "def _norm_title_key(name: str) -> str:\n    return _singular_title_key(_norm_title_key_inner(name))\n\n\ndef _norm_title_key_inner(name: str) -> str:"),
    ("curate: the merged-away page is snapshotted before deletion",
     '        with write_reason("merge"):\n            _snapshot_version(loser, "")\n        loser.unlink()',
     "        loser.unlink()"),
    # Everything in the write tier touches ONE page; these rewrite the whole wiki or
    # delete. Revoking deletion must not require revoking paragraph edits.
    ("curate: merge and rename need the curate key, not the write key",
     '    ok, err = _api_auth("curate_key")\n    if ok:\n        return True, None',
     '    ok, err = _api_auth("mcp_key")\n    if ok:\n        return True, None',
     "tools/serve.py"),
    # A destructive default is the wrong way round for the one call that deletes.
    ("curate: merge defaults to a dry run",
     "    dry = data.get(\"dry_run\")\n    dry = True if dry is None else bool(dry)",
     "    dry = bool(data.get(\"dry_run\"))",
     "tools/serve.py"),
    ("curate: the client mirrors that default",
     "                        dry_run=True if args.get(\"dry_run\") is None\n                        else bool(args.get(\"dry_run\")))",
     "                        dry_run=bool(args.get(\"dry_run\")))",
     "tools/mcp_server.py"),
    # A link whose display text WAS the old title is what the rename declares wrong:
    # repointing it relabels "United Nations" as an airline.
    ("curate: a link bearing the old title is stripped, not repointed",
     "            if new_title and label.strip().lower() == old_title.lower():\n                out[\"stripped\"] += 1\n                return label",
     "            if False:\n                out[\"stripped\"] += 1\n                return label"),
    # The half-move is worse than the misfile: _OPENER, section_inventory and
    # bleeding_titles all read the FIELD, not the directory.
    ("curate: a move between directories carries type: along",
     "    if want_type and old_dir != new_dir:",
     "    if False:"),
    ("curate: rename refuses an immutable page",
     "    why = immutable_page_reason(src)\n    if why:\n        out[\"error\"] = why\n        return out",
     "    why = None"),
    # index.md links by the old path and is deliberately not repointed, so it must be
    # REBUILT or the rename leaves the dead link the repoint used to fix.
    ("curate: rename rebuilds the index it refuses to patch",
     "    _rebuild_index({})\n    _title_map_cache_reset()",
     "    _title_map_cache_reset()"),
    # A report that lists every page says nothing; source pages are one-per-ingest.
    ("curate: the duplicate scan excludes source and generated pages",
     '        if (rel.parts and rel.parts[0] == "sources") or is_generated_page(p):\n            continue',
     "        if False:\n            continue"),
    # A tool that always answers 501 is worse than one that is not offered.
    ("curate: tools are advertised only when the key exists",
     '    return TOOLS + (CURATE_TOOLS if getattr(client, "curate_key", "") else [])',
     "    return TOOLS + CURATE_TOOLS",
     "tools/mcp_server.py"),
    # Picked from the ROUTE so a new curation route cannot be authenticated with the
    # lesser key by whoever writes its call_tool branch.
    ("curate: the key is chosen by route",
     '        if "/curate/" in route and self.curate_key:\n            return self.curate_key',
     "        if False:\n            return self.curate_key",
     "tools/mcp_server.py"),
    # The editor refused only a bad path and a missing page while the agent tools refused
    # source pages and the generated ones -- one rule, two answers.
    ("mcpwrite: the editor consults the immutability rule",
     '    _why = immutable_page_reason(p)\n    if _why:\n        return {"error": _why, "code": "IMMUTABLE"}, 400',
     "    pass",
     "tools/serve.py"),
    # NOTE the first version of this mutation was `return None or ("wiki/sources/...")`,
    # which evaluates to the string -- a NO-OP, reported as MISSED and indistinguishable
    # from an untested guard. A MISSED verdict has three causes, not two: the guard is
    # untested, the test cannot reach it, or the mutation does nothing.
    ("mcpwrite: a source page stays immutable",
     '        rp.relative_to((WIKI_DIR / "sources").resolve())\n        return ("wiki/sources/ pages are immutable',
     '        rp.relative_to((WIKI_DIR / "sources").resolve())\n        return None\n        return ("wiki/sources/ pages are immutable'),
    ("mcpwrite: the generated pages stay un-writable",
     "    for _reserved in _GENERATED_PAGES:\n        if rp == (WIKI_DIR / _reserved).resolve():",
     "    for _reserved in _GENERATED_PAGES:\n        if False:"),
    # A human does not stop typing at a token ceiling; a model does. This is the one guard
    # the editor legitimately lacks and an MCP write legitimately needs.
    ("mcpwrite: a rewrite ending mid-thought is refused",
     "    if not _is_heading_tail and not new_stripped.endswith(_SENTENCE_END):",
     "    if False:",
     "tools/serve.py"),
    ("mcpwrite: a rewrite filling the declared budget is refused",
     "    if budget_chars and len(new_body) >= budget_chars * 0.95:",
     "    if False:",
     "tools/serve.py"),
    ("mcpwrite: lost frontmatter is refused",
     '    if not new_body.lstrip().startswith("---"):',
     "    if False:",
     "tools/serve.py"),
    ("mcpwrite: the write route runs the truncation check at all",
     "        why = _truncation_refusal(old, content, budget_chars,\n                                  bool(data.get(\"acknowledge_shrink\")))",
     "        why = None",
     "tools/serve.py"),
    # The save route refused a source page and the Edit button on every wiki page still
    # led to the editor, so the refusal arrived after the typing.
    ("editor: an immutable page offers no Edit button",
     "        immutable=immutable_page_reason(p),",
     "        immutable=None,",
     "tools/serve.py"),
    ("editor: /edit refuses an immutable page outright",
     '    _why = immutable_page_reason(p)\n    if _why:\n        abort(403, description=_why)',
     "    _why = None",
     "tools/serve.py"),
    # A merge deletes the loser and snapshots its final content first, and the merge route
    # hands back /wiki/<loser>/history as where that content lives. The resolver aborted on
    # a missing file, so the one history that is the only copy of anything was the one that
    # 404'd — a backstop nobody can reach is not a backstop.
    ("history: a deleted page's history still resolves",
     "    if not p.exists() and not _history_dir_for(p).is_dir():",
     "    if not p.exists():",
     "tools/serve.py"),
    ("history: a path with no history at all still 404s",
     "    if not p.exists() and not _history_dir_for(p).is_dir():\n        abort(404)",
     "    if False:\n        abort(404)",
     "tools/serve.py"),
    ("history: a deleted page is not read as though it were live",
     "    _live = p.is_file()",
     "    _live = True"),
    # from agent import HISTORY_DIR binds the VALUE, and this decides a 404 now.
    ("history: the store's root is resolved at call time",
     "    import agent as _agent\n    return _agent.HISTORY_DIR.resolve()",
     "    return HISTORY_DIR.resolve()",
     "tools/serve.py"),
    # Validated one string and handed on another: they differ for anything carrying `..`,
    # and every caller resolves it again for itself.
    ("mcp: the normalised path is the one handed on",
     '    return f"wiki/{rel.as_posix()}", None',
     "    return path, None",
     "tools/serve.py"),
    # auth.py built wiki/.user.json from a path captured at import, so no test could
    # isolate auth state: writes hit the developer's real file, and a fresh container
    # reported 132 failures because require_login needs a gitignored artifact.
    ("auth: the account file follows the rebound wiki",
     "def _user_file() -> Path:\n    return WIKI_DIR / \".user.json\"",
     "_CAPTURED = WIKI_DIR / \".user.json\"\n\n\ndef _user_file() -> Path:\n    return _CAPTURED",
     "tools/auth.py"),
    ("auth: the harness gives the temp wiki its own account",
     "            auth._write(auth._user_file(), _test_account())",
     "            pass",
     "tests/harness.py"),
    ("auth: the harness restores auth's global on exit",
     "        if self._saved_auth_wiki is not None:\n            auth.WIKI_DIR = self._saved_auth_wiki",
     "        if False:\n            auth.WIKI_DIR = self._saved_auth_wiki",
     "tests/harness.py"),

    # A page must never link to its own file. Reported from a live cleanup and confirmed
    # on two pages: merge_page's repoint loop turned the survivor's own link to the loser
    # into a self-link, os.path.relpath made it a BARE sibling filename that resolved (so
    # lint stayed quiet), and rename_page then moved the file and broke it.
    ("selflink: the survivor's own link is stripped, not repointed",
     "            if _self:\n                result[\"self_links_stripped\"] = (",
     "            if False:\n                result[\"self_links_stripped\"] = (",
     "tools/agent.py"),
    ("selflink: rename handles the renamed page's own links",
     "    new_text, _self_stripped, _self_frag = strip_self_links(src, new_text)",
     "    _self_stripped = _self_frag = 0"),
    ("selflink: heal repairs the pages already carrying one",
     "                _nos, _n_self, _n_frag = strip_self_links(f, new)",
     "                _nos, _n_self, _n_frag = new, 0, 0"),
    # A link to one's own SECTION is real navigation; a bare fragment is both correct and
    # rename-proof, which repointing the path would not be.
    ("selflink: a fragment self-link keeps its fragment",
     '        if frag:\n            refrag += 1\n            return f"[{label}](#{frag})"',
     "        if frag:\n            refrag += 1\n            return label"),
    # Stripping every link rather than only self-links would quietly flatten the wiki.
    ("selflink: only links to the page ITSELF are touched",
     "            if (page.parent / path_part).resolve() != me:\n                return m.group(0)",
     "            if False:\n                return m.group(0)"),

    # The MCP log line is the only record of a connector's work: an ingest's tool calls
    # stream to the chat page and are saved, and nothing anywhere recorded an MCP
    # client's. It is also the only instrument for "I added the connector and nothing
    # happened" -- a line means Claude reached Lobotomy, silence means it did not.
    ("mcplog: a tool call is labelled by its tool and target",
     '    if method != "tools/call":\n        return method',
     "    if True:\n        return method",
     "tools/serve.py"),
    ("mcplog: page content is never written to the log",
     '    for k in _SIZED_ARGS:\n        v = args.get(k)\n        if isinstance(v, str):\n            parts.append(f"{k} {len(v):,} chars")',
     '    for k in _SIZED_ARGS:\n        v = args.get(k)\n        if isinstance(v, str):\n            parts.append(f"{k}={v}")',
     "tools/mcp_server.py"),
    ("mcplog: only whitelisted arguments are previewed",
     "    for k in _PREVIEW_ARGS:\n        v = args.get(k)",
     "    for k in list(args):\n        v = args.get(k)",
     "tools/mcp_server.py"),
    ("mcplog: the preview is bounded",
     '    return out if len(out) <= limit else out[:limit - 1] + "…"',
     "    return out",
     "tools/mcp_server.py"),
    ("mcplog: the outcome is read from the body, not the status",
     '    if result.get("isError"):',
     "    if False:",
     "tools/serve.py"),
    ("mcplog: a label failure never fails the request",
     "    except Exception:                                          # noqa: BLE001\n        # A label must never be the reason a request fails, or logging the call becomes\n        # more dangerous than not logging it.\n        return f\"tools/call {name}\"",
     '    except ZeroDivisionError:\n        return f"tools/call {name}"',
     "tools/serve.py"),

    # /mcp is the endpoint an account-level connector reaches: no file anywhere, no local
    # process, which is the only shape that works from a phone.
    # Asked "how do i add both keys" — you cannot, a connector carries one header, so the
    # curation key has to be a real superset or the write tools are advertised and answer
    # 501 for ever to anyone who generated only that one.
    # The per-line token gate is a PREFILTER, not a guard: deleting it makes the
    # autolinker slower and not wrong, so no test can catch its removal and none should
    # claim to. What is mutable is its CORRECTNESS — a gate built on the wrong string, or
    # one that goes stale, silently stops creating links.
    ("worker: one bad job does not kill the queue",
     '                log.exception("Job %s: worker loop crashed — recovering", job_id)\n'
     '                self._abandon(job_id)',
     '                raise',
     "tools/job_queue.py"),
    ("worker: a crash still releases the dedupe key",
     "        try:\n            self._release_key(job_id)\n        except Exception:",
     "        try:\n            pass\n        except Exception:",
     "tools/job_queue.py"),
    ("worker: task_done runs even when the body crashed",
     "            finally:\n"
     "                # In a finally, and removed from the end of the body: a crash that\n"
     "                # skipped it would leave `join()` waiting on this job for ever.\n"
     "                self._q.task_done()",
     "            finally:\n"
     "                # In a finally, and removed from the end of the body: a crash that\n"
     "                # skipped it would leave `join()` waiting on this job for ever.\n"
     "                pass",
     "tools/job_queue.py"),
    ("cancelnote: clearing the queue is not an error",
     '''fp.write(json.dumps({"type": "cancelled",
                                         "content": "Queue cleared before this job started — "''',
     '''fp.write(json.dumps({"type": "error",
                                         "content": "Queue cleared before this job started — "''',
     "tools/job_queue.py"),
    ("cancelnote: dropping one job is not an error",
     '''fp.write(json.dumps({"type": "cancelled",
                                     "content": "Removed from the queue before it started "''',
     '''fp.write(json.dumps({"type": "error",
                                     "content": "Removed from the queue before it started "''',
     "tools/job_queue.py"),
    ("cancelnote: the reading list renderer handles a cancellation",
     "          } else if (ev.type === 'cancelled') {\n            // A stop the USER asked for",
     "          } else if (ev.type === '__never__') {\n            // A stop the USER asked for",
     "tools/templates/inbox.html"),
    ("cancelnote: the reader renderer handles a cancellation",
     "          } else if (ev.type === 'cancelled') {\n            // Must match inbox.html",
     "          } else if (ev.type === '__never__') {\n            // Must match inbox.html",
     "tools/templates/reader.html"),
    ("linegate: the gate reads the folded, lowered line",
     'lines_tokens = [frozenset(re.findall(r"\\w+", s)) for s in lines_lower]',
     'lines_tokens = [frozenset(re.findall(r"\\w+", s)) for s in lines]'),
    # Anchored on the preceding line, because `server/discover` carries the same
    # `instructions` field and the bare line now matches twice — mutate.py refuses an
    # ambiguous anchor, and test_mutation_anchors caught it in milliseconds.
    # Anchored on the preceding line, because `server/discover` carries the same
    # `instructions` field and the bare line matches twice — mutate.py refuses an
    # ambiguous anchor, and test_mutation_anchors caught that in milliseconds.
    ("mcpinstr: initialize carries the orientation block",
     '            "serverInfo": {"name": "lobotomy", "version": server_version(client)},\n'
     '            # The protocol\'s own slot for server documentation, and the only one a\n'
     '            # connector reads before its first tool call. See `INSTRUCTIONS`.\n'
     '            "instructions": instructions_for(client),',
     '            "serverInfo": {"name": "lobotomy", "version": server_version(client)},\n'
     '            "instructions": "",',
     "tools/mcp_server.py"),
    # Compilation is LAZY and its absence cannot be caught as a failure — reverting it
    # makes the autolinker slower, not wrong. What is mutable is its correctness and its
    # call site, which is the shape CLAUDE.md records as un-applying itself silently.
    ("lazycompile: the compile is deferred to the substitution site",
     "        combined = _title_regex_cache.get(title)",
     "        combined = _build_title_regex(title)"),
    ("lazycompile: the deferred compile actually happens",
     "            if combined is None:\n                combined = _build_title_regex(title)",
     "            if combined is None:\n                pass"),
    ("deferlink: the scope actually defers the link pass",
     "    if _in_deferred_autolink():\n        _link_tl.defer.append(rel)\n        return",
     "    if False:\n        _link_tl.defer.append(rel)\n        return"),
    ("deferlink: a crashed pass releases the page",
     "    finally:\n        with _link_lock:\n            _link_pending.pop(rel, None)",
     "    finally:\n        pass"),
    # Anchored on the comment below the test, not the test alone: `_mark_link_dirty`
    # gave `if rel in _link_pending:` a second occurrence and mutate.py refuses an
    # ambiguous anchor. An anchor is a dependency on a spelling.
    ("lookup: a no_autolink title is not reported",
     '        if title.lower() in _no_autolink_titles:',
     '        if False:'),
    ("lookup: a one-word title matched in lowercase is not a mention",
     '            if one_word and not hit[:1].isupper():',
     '            if False:'),
    ("lookup: a title inside a URL or code span is not a mention",
     '            hit = m.group(2)',
     '            hit = m.group(0)'),
    ("lookup: a submitted text is bounded before it is scanned",
     '    if len(text) > _LOOKUP_TEXT_LIMIT:',
     '    if False:'),
    ("lookup: two names for one page count as one mention",
     '        h["count"] = sum(1 for i, (a, b) in enumerate(keep)',
     '        h["count"] = len(keep) + 0 * sum(1 for i, (a, b) in enumerate(keep)'),
    ("lookup: no page body is returned",
     '        h.update({"title": title, "blurb": blurb,',
     '        h.update({"title": title, "blurb": blurb, "body": locals().get("body", ""),'),
    ("lookup: the phrase gate collapses whitespace so a wrapped name still matches",
     '    return re.sub(r"\\s+", " ",\n                  _fold_diacritics(s).lower().translate(_LOOKUP_CANON_MAP))',
     '    return _fold_diacritics(s).lower().translate(_LOOKUP_CANON_MAP)'),
    ("lookup: a comma in a title is optional in the text",
     '_LOOKUP_CANON_MAP[ord(",")] = None',
     '_LOOKUP_CANON_MAP[ord(",")] = ","'),
    ("lookup: the push key does not reach /api/lookup",
     '"lookup_key": ("lookup_key", "mcp_key", "curate_key")}',
     '"lookup_key": ("lookup_key", "mcp_key", "curate_key", "push_key")}',
     'tools/serve.py'),
    ("cas: a slow link pass may not overwrite an edit that landed during it",
     '        _atomic_write(target_p, new_content, expect=content)',
     '        _atomic_write(target_p, new_content)'),
    ("cas: a stale expect is refused rather than written",
     '            if _now != expect:',
     '            if False:'),
    ("cas: the compare and the rename happen under one lock",
     '    with _page_write_lock(p):\n        if expect is not None:',
     '    if True:\n        if expect is not None:'),
    ("cas: replace_text compares against the text it read",
     '        _atomic_write(p, new_content, expect=content)',
     '        _atomic_write(p, new_content)'),
    ("cas: a lost deferred race is retried rather than dropped",
     '        _mark_link_dirty(target_str_rel(target_p))',
     '        pass'),
    ("deferlink: a second request for a running page is coalesced",
     "        if rel in _link_pending:\n            # A pass is already running",
     "        if False:\n            # A pass is already running"),
    ("deferlink: the replace route defers its link",
     "    with deferred_autolink() as _queued:",
     "    if (_queued := []) is not None:",
     "tools/serve.py"),
    ("deferlink: the write route hands its link to a thread",
     '        _spawn_autolink(rel, "mcp-rewrite")',
     "        pass",
     "tools/serve.py"),
    ("citeslug: a bare slug resolves to its source page",
     '        if not rel.startswith("sources/"):',
     "        if False:"),
    ("whichsource: the answers that mean do-not-cite are documented",
     "nothing should be cited: 'unknown', 'pruned' (the page has been written to ",
     "nothing should be cited. ",
     "tools/mcp_server.py"),
    ("titlemapsweep: the sweep actually skips the backstop scan",
     "        if _in_title_map_sweep():\n            return _title_map_cache",
     "        if False:\n            return _title_map_cache"),
    ("titlemapsweep: relink_all runs inside the sweep",
     '    with write_reason("relink"), title_map_sweep():',
     '    with write_reason("relink"):'),
    ("titlemapsweep: the scope is restored when it ends",
     "        _sweep_tl.title_map = prev",
     "        pass"),
    ("titlemapsweep: the scan ignores index pages and non-markdown",
     '                    if name == "index.md" or not name.endswith(".md"):',
     "                    if False:"),
    ("mcpversion: the handshake names the code that is running",
     '    return str(getattr(client, "server_version", "") or "unknown")',
     '    return "1"',
     "tools/mcp_server.py"),
    ("mcpversion: the stamp names how many tools this credential gets",
     'f"your credential {len(tools_for(client))} tools.',
     'f"your credential many tools.',
     "tools/mcp_server.py"),
    ("mcpdiscover: discover reports the versions we actually serve",
     '            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),',
     '            "supportedVersions": ["2026-07-28"],',
     "tools/mcp_server.py"),
    ("mcpdiscover: the advertisement is not cached across credentials",
     '            "cacheScope": "private",',
     '            "cacheScope": "public",',
     "tools/mcp_server.py"),
    ("mcpinstr: the orientation is scoped to the client's tier",
     '    if getattr(client, "curate_key", ""):\n        return version_stamp(client) + "\\n" + INSTRUCTIONS + "\\n" + CURATE_INSTRUCTIONS',
     '    if True:\n        return version_stamp(client) + "\\n" + INSTRUCTIONS + "\\n" + CURATE_INSTRUCTIONS',
     "tools/mcp_server.py"),
    ("mcpremote: the curation key satisfies the write tier",
     '_KEY_SUPERSETS = {"mcp_key": ("mcp_key", "curate_key"),',
     '_KEY_SUPERSETS = {"mcp_key": ("mcp_key",),',
     "tools/serve.py"),
    ("mcpremote: auth fails closed on the whole accepted set",
     "    if not accepted:",
     "    if False:",
     "tools/serve.py"),
    ("mcpremote: the endpoint fails closed with no key configured",
     '    if not write and not curate:\n        return None, ({"error": "MCP is not configured',
     '    if False:\n        return None, ({"error": "MCP is not configured',
     "tools/serve.py"),
    ("mcpremote: the bearer comparison is constant time",
     "    if curate and hmac.compare_digest(tok, curate):",
     "    if curate and tok == curate:",
     "tools/serve.py"),
    ("mcpremote: a bad key is refused rather than defaulting to a tier",
     '    return None, ({"error": "Invalid API key", "code": "FORBIDDEN"}, 403)',
     "    return _McpLoopbackClient(key=write), None",
     "tools/serve.py"),
    # tools/list hiding a tool is a courtesy; the refusal has to come from the route.
    ("mcpremote: the write key is not handed the curate key",
     "        if \"/curate/\" in route and self.curate_key:\n            return self.curate_key\n        return self.key",
     "        return self.curate_key or self.key",
     "tools/serve.py"),
    # A notification must get no reply: answering one is a protocol error some clients
    # treat as fatal, and notifications/initialized is the first thing every client sends.
    ("mcpremote: a notification is answered with nothing",
     '    if not replies:\n        # Every message was a notification.',
     '    if False:\n        # Every message was a notification.',
     "tools/serve.py"),
    ("mcpremote: a refused tool call is a result, not a transport error",
     "            raise _mcp_module().ApiError(body.get(\"error\") or f\"HTTP {resp.status_code}\")",
     "            return body",
     "tools/serve.py"),
    # Reflecting any string claims support for a wire shape nobody here has read.
    ("mcpremote: only a declared protocol version is echoed",
     "        version = want if want in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION",
     "        version = want or PROTOCOL_VERSION",
     "tools/mcp_server.py"),
    ("mcpremote: the stdio wrapper still writes its reply",
     "    reply = handle_message(client, msg)\n    if reply is not None:\n        _respond(reply)",
     "    handle_message(client, msg)",
     "tools/mcp_server.py"),
    ("mcpwrite: the write route checks immutability",
     "    why = immutable_page_reason(p)\n    if why:\n        return None, ({\"error\": why, \"code\": \"IMMUTABLE\"}, 400)",
     "    why = None",
     "tools/serve.py"),
    # The default shipped at 200,000 tokens, which claims ~800,000 chars in one response.
    # Four guards scale off it, so the claim approves a rewrite that runs out of room, and
    # a truncation to 63% of a page slips under update_file's 40% shrink refusal.
    ("mcpkey: the client's declared budget is one it can emit",
     "DEFAULT_BUDGET_TOKENS = 64_000",
     "DEFAULT_BUDGET_TOKENS = 200_000",
     "tools/mcp_server.py"),
    # A key file other accounts can read is strictly worse than the env var it replaced,
    # and the permission check is the whole argument for the change.
    ("mcpkey: a loose key file is refused",
     "    if mode & (stat.S_IRWXG | stat.S_IRWXO):",
     "    if False:",
     "tools/mcp_server.py"),
    # Revoking and having the old key keep working is the one outcome this must not
    # produce: config.json may still hold one, so an empty settings entry means REVOKED.
    ("mcpkey: an empty settings entry means revoked, not fall-through",
     '    val = settings.get(f"api_{key_name}")\n    if val is not None:\n        return str(val).strip()',
     '    val = settings.get(f"api_{key_name}")\n    if val:\n        return str(val).strip()',
     "tools/serve.py"),
    # A damaged .user.json must not be read as "no key set, so allow everything".
    ("mcpkey: a damaged settings store fails closed",
     "    try:\n        settings = get_settings() or {}\n    except Exception:                      # a damaged .user.json must not open the door\n        settings = {}",
     "    settings = get_settings() or {}",
     "tools/serve.py"),
    ("mcpkey: revoke stores an empty value rather than deleting it",
     '        update_settings({f"api_{which}": ""})',
     "        pass",
     "tools/serve.py"),
    ("mcpkey: the key is never logged",
     '    log.info("%s generated from /settings (%d chars)", which, len(key))',
     '    log.info("%s generated from /settings: %s", which, key)',
     "tools/serve.py"),

    # Four guards derive a threshold from the caller's output budget. Reading config
    # instead refuses an MCP client a rewrite it can actually perform, on exactly the
    # RATCHET sections nothing else can repair.
    ("mcp: the budget is the caller's, not config's",
     "    return cmp_len <= output_budget_chars() // 2",
     '    return cmp_len <= (cfg_int("llm", "max_tokens", default=16384) * 4) // 2'),
    # serve.py's threads are reused, so a budget left set applies to whatever that thread
    # serves next — an ingest silently running with an MCP client's limits.
    ("mcp: the scoped budget is restored",
     "    finally:\n        _tl._output_budget_tokens = prev",
     "    finally:\n        pass"),
    ("mcp: an absurd declared budget is clamped",
     "    _tl._output_budget_tokens = min(n, _MAX_OUTPUT_BUDGET_TOKENS)",
     "    _tl._output_budget_tokens = n"),
    # push_key is on a phone and can only add a reading-list item; mcp_key reads the whole
    # wiki. Sharing the secret means revoking one breaks the other.
    # Anchored on the SEARCH route, whose next line is unique: read and report open with
    # the identical two lines, so an anchor there matches twice and mutate.py reports
    # STALE — which tests nothing at all.
    ("mcp: it has its own key, not the push key",
     '    ok, err = _api_auth("mcp_key")\n    if not ok:\n        return err\n    q = (request.args.get("q") or "").strip()',
     '    ok, err = _api_auth()\n    if not ok:\n        return err\n    q = (request.args.get("q") or "").strip()',
     "tools/serve.py"),
    ("mcp: a path is contained by RESOLVING, not by a prefix test",
     '        rel = resolved.relative_to(WIKI_DIR.resolve())\n    except (ValueError, OSError):\n        return "", {"error": "path escapes the wiki", "code": "BAD_PATH"}',
     '        rel = Path(path)\n    except (ValueError, OSError):\n        return "", {"error": "path escapes the wiki", "code": "BAD_PATH"}',
     "tools/serve.py"),
    ("mcp: the history store is not a page",
     '    if ".history" in rel.parts:',
     "    if False:",
     "tools/serve.py"),
    # Dropping the section bodies was not enough: a REPEAT quotes both copies of a
    # paragraph, so nine similar ones made a 331KB reply about a 40KB page.
    ("mcp: quoted excerpts in findings are clipped",
     "        return obj if len(obj) <= limit else obj[:limit - 1] + \"…\"",
     "        return obj",
     "tools/serve.py"),
    ("mcp: the number of findings per check is capped",
     "        if isinstance(v, list) and len(v) > _MCP_MAX_FINDINGS:",
     "        if False:",
     "tools/serve.py"),
    # Flask threads are reused, so without this a read inherits the previous request's
    # read coverage and read-before-write passes on a page this caller has never seen.
    ("mcp: each request starts a clean session",
     '    init_session()\n    with output_budget(_mcp_budget()):\n        if section:',
     '    with output_budget(_mcp_budget()):\n        if section:',
     "tools/serve.py"),

    # An ingest was handed 93,637 chars of one section and asked to rewrite it against a
    # 65,536-char output budget. It had no legal move. Both doors that hand a section back
    # must cap it — capping one routes the model into the other.
    ("section-handback: the cap exists at all",
     '    if _section_rewritable(_unlinked_len(text)):\n        return f"{heading}\\n{text}"',
     '    if True:\n        return f"{heading}\\n{text}"'),
    ("section-handback: read_section goes through it",
     '    return f"{_section_handback(path, section, heading, body[start:end].strip())}{outline}"',
     '    return f"{heading}\\n{body[start:end].strip()}{outline}"'),
    ("section-handback: the unread-section refusal goes through it too",
     '            f\'{_section_handback(path, section, heading, old_text)}\\n</section>\'',
     '            f\'{heading}\\n{old_text}\\n</section>\''),
    # Bounding each block's preview bounds nothing: 600 short bullets outlined to a
    # payload LARGER than the text it stood in for.
    ("section-handback: the outline is bounded in block COUNT",
     '    for flat in flats[:max_blocks]:',
     '    for flat in flats:'),
    # A refusal naming a move that cannot be made is principle 4's worst case: telling the
    # model to MERGE into text it was never given.
    ("section-handback: the refusal's advice follows its payload",
     '        _quoted = _section_rewritable(_unlinked_len(old_text))',
     '        _quoted = True'),
    ("page-report: RATCHET reports a section no tool can consolidate",
     '        if s["generated"] or s["is_title"] or _section_rewritable(s["chars"]):\n            continue',
     '        if True:\n            continue',
     "tools/page_report.py"),
    ("heading-rule: a date used as a qualifier",
     '        elif (_DATED_HEADING_RE.search(name)\n'
     '                and not _NAMED_EVENT_HEADING_RE.match(name)):\n'
     '            bad.append((name, "names a date"))',
     '        elif False:\n            bad.append((name, "names a date"))'),
    # The exemption is the half that was reversed, so it needs its own: dropping it
    # restores a blanket refusal that costs a round and pushes toward a worse name.
    ("heading-rule: a leading year is a named event and allowed",
     "                and not _NAMED_EVENT_HEADING_RE.match(name)):",
     "                and not False):"),
    # And the budget is what the blanket rule was a proxy for: eight of the eleven
    # sections that prompted it had no date in the name at all.
    ("heading-rule: a third new section on one page is refused",
     "        if _budget_refusal:\n            log.warning(",
     "        if False:\n            log.warning("),
    ("heading-rule: the new-section count is only spent on a successful write",
     "    if _is_new_section:\n        try:\n            _seen = _ctx()._session_new_sections",
     "    if False:\n        try:\n            _seen = _ctx()._session_new_sections"),
    # Five doors into the reading list each had their own copy of the capture, and every
    # bug in that family came from the copies disagreeing.
    ("capture: one duplicate comparison for every door",
     '    dup = _find_existing_capture(url=url) if url else None',
     '    dup = None',
     "tools/serve.py"),
    # Two routes compared the stored url: verbatim, so a link shared with ?utm_source= was
    # deduped by the web form and saved twice by the share sheet.
    ("capture: the comparison is the normalized key, not the raw url",
     '            have = (fm.get("url") or "").strip().strip(\'"\\\'\')\n            if have and _dupe_url_key(have) == want_url:\n                try:',
     '            have = (fm.get("url") or "").strip().strip(\'"\\\'\')\n            if have == url:\n                try:',
     "tools/serve.py"),
    # A newline in a caller-supplied value injects a frontmatter field; fm_quote escapes
    # quotes and backslashes but cannot help with that.
    ("capture: a frontmatter value is collapsed to one line before quoting",
     '    return fm_quote(re.sub(r"\\s+", " ", str(value)).strip()[:limit])',
     '    return fm_quote(str(value).strip()[:limit])',
     "tools/serve.py"),
    ("capture: a caller-supplied title is quoted at all",
     '    fm = ["---", f"title: {_fm_line_value(title)}"]',
     '    fm = ["---", f\'title: "{title}"\']',
     "tools/serve.py"),
    # expect_body="" is what stops a background fetch overwriting a pasted article.
    ("capture: the background fetch cannot overwrite a paste",
     '        _fetch_and_patch(dest, url, expect_body="")\n    return {"created": True',
     '        _fetch_and_patch(dest, url)\n    return {"created": True',
     "tools/serve.py"),
    ("capture: a slug collision never overwrites",
     '    dest = RAW_DIR / _unique_raw_name(filename or f"{slug}.md")',
     '    dest = RAW_DIR / (filename or f"{slug}.md")',
     "tools/serve.py"),
    # A URL lookup needs the url: field, not the whole article; at 600 captures the old
    # scan was ~60MB of reads per save.
    ("capture: a url lookup reads frontmatter, not whole articles",
     '    if want_url and not want_body:',
     '    if False:',
     "tools/serve.py"),
    # A capture whose frontmatter runs past the bounded read must still be found, or the
    # add path reports "not saved" for an article that is here and writes over it.
    ("capture: long frontmatter falls back to a full read",
     '        if head.startswith("---") and "\\n---" not in head[3:]:',
     '        if False:',
     "tools/serve.py"),
    # The source-page map is cached between requests because /inbox/list was 1,590 file
    # reads every 8 seconds per tab — six concurrent listings took 3.5s each, and a POST
    # arriving in that convoy waited behind all of it.
    ("inbox poll: the source-page map is cached between requests",
     '    if cached is not None and cached[0] == key and key:\n        return cached[1]',
     '    if False:\n        return cached[1]',
     "tools/serve.py"),
    # The half that must survive: an article becomes wikified by an ingest CREATING its
    # source page, which changes the directory, which is what invalidates this.
    ("inbox poll: a new source page invalidates the cached map",
     '        return (sdir.stat().st_mtime_ns, n)',
     '        return (0, 0)',
     "tools/serve.py"),
    # () means the directory could not be read; caching against it freezes the map.
    ("inbox poll: an unreadable sources directory is not a cache key",
     '    if cached is not None and cached[0] == key and key:',
     '    if cached is not None and cached[0] == key:',
     "tools/serve.py"),
    ("inbox poll: the shared map is read-only",
     '    view = types.MappingProxyType(idx)',
     '    view = idx',
     "tools/serve.py"),
    # A source page is immutable once written, so a lookup list the reader cannot see is
    # a permanent lowercase list AND a set of pages done() never demands.
    ("lookup rows: a numbered list is a list",
     '            b = re.match(r"^[-*+]\\s+(.*\\S)", s) or re.match(r"^\\d+[.)]\\s+(.*\\S)", s)',
     '            b = re.match(r"^[-*+]\\s+(.*\\S)", s)'),
    ("lookup rows: a table row is a list row",
     '                marked.append(cells[0])',
     '                pass'),
    ("lookup rows: bare lines count when nothing is marked",
     '        for raw in (marked or bare):',
     '        for raw in marked:'),
    # With bullets present an unmarked line is an introduction, and counting it makes the
    # lowercase check cry wolf on "the following entities appear:".
    ("lookup rows: a bare line is ignored when the section has markers",
     '        for raw in (marked or bare):',
     '        for raw in (marked + bare):'),
    ("lookup rows: a table header is not a name",
     '                if _norm_heading(cells[0]) in ("name", "entity", "concept", "names",',
     '                if False and _norm_heading(cells[0]) in ("name", "entity", "concept", "names",'),
    ("tag: the todo: FIELD goes with the tag, not just the tag",
     '                new = _drop_fm_field(new, "todo")',
     '                pass'),
    ("tag: a hand-written todo: is kept, not deleted",
     "            if fm_scalar(_m.group(1)) == _CARRY_TODO_FM:", "            if True:"),
    ("tag: dropping a field is scoped to the frontmatter block",
     '''    m = re.match(r"^---\\s*\\n(.*?\\n)(---\\s*\\n)", content, re.DOTALL)
    if not m:
        return content
    fm = re.sub(r"^" + re.escape(field) + r":.*\\n", "", m.group(1),
                count=1, flags=re.MULTILINE)
    return content[:m.start(1)] + fm + content[m.end(1):]''',
     '''    return re.sub(r"^" + re.escape(field) + r":.*\\n", "", content,
                  count=1, flags=re.MULTILINE)'''),
    ("tag: only a UTILITY tag may be cleared by a tool",
     "    if not is_utility_tag(tag):", "    if False:"),
    ("tag: the tag may not outlive the body marker",
     "    marker = _CARRY_TODO_RE.search(content)", "    marker = None"),
    ("tag: an immutable page is refused",
     '''    why = immutable_page_reason(p)
    if why:
        out["error"] = why
        return out

    content = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^tags:.*$", content, re.MULTILINE)''',
     '''    content = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^tags:.*$", content, re.MULTILINE)'''),
    ("tag: the route is reachable from the tool dispatch",
     '        r = client.post("/api/mcp/tag", path=args.get("path", ""),\n'
     '                        tag=args.get("tag", ""), on=bool(args.get("on", False)))',
     '        r = {"changed": True}', "tools/mcp_server.py"),
    ("tag: the dispatch forwards the DIRECTION it was asked for",
     '                        tag=args.get("tag", ""), on=bool(args.get("on", False)))',
     '                        tag=args.get("tag", ""), on=False)', "tools/mcp_server.py"),
    ("tag: setting a tag is not refused by the body marker",
     '    if on:\n        # Appended rather than sorted in:',
     '    if on and False:\n        # Appended rather than sorted in:'),
    ("tag: asking for what the page already says writes nothing",
     '    _has = out["tag"] in tags\n    if _has == bool(on):',
     '    _has = out["tag"] in tags\n    if False:'),
    ("tag: the route takes a real boolean, never truthiness",
     '    on = data.get("on", False)\n    if not isinstance(on, bool):',
     '    on = data.get("on", False)\n    if False:', "tools/serve.py"),
    ("lookup lists: the lowercase ratio is per SECTION, not pooled",
     "        for _sec, _secrows in lookup_list_sections(body):\n"
     "            _alpha = [r for r in _secrows if any(c.isalpha() for c in r)]",
     "        for _sec, _secrows in [('all', lookup_list_rows(body))]:\n"
     "            _alpha = [r for r in _secrows if any(c.isalpha() for c in r)]"),
    ("lookup lists: each list is read as its own group",
     "        if rows:\n            out.append((_norm_heading(m.group(1).lstrip(\"#\").strip()), rows))",
     "        if rows:\n            out.append((\"all\", rows))"),
    ("lookup lists: which heading is the list is _norm_heading's question",
     '        if _norm_heading(m.group(1).lstrip("#").strip()) not in _LOOKUP_LIST_SECTIONS:',
     '        if m.group(1).lstrip("#").strip() not in ("Entities", "Concepts"):'),
    ("lookup lists: the section terminator matches the same headings the opener does",
     r'_LOOKUP_SECTION_SPLIT_RE = r"^(#{1,6}[ \t]*\S.*?)[ \t]*$(.*?)(?=^#{1,6}[ \t]*\S|\Z)"',
     r'_LOOKUP_SECTION_SPLIT_RE = r"^(#{1,6}[ \t]*\S.*?)[ \t]*$(.*?)(?=^#{1,6}[ \t]|\Z)"'),
    ("lookup rows: the lowercase check and done() share one reader",
     '        for _sec, _secrows in lookup_list_sections(body):',
     '        for _sec, _secrows in [("all", [l.strip("-*+ ") for l in body.splitlines()'
     ' if l.strip().startswith(("-", "*", "+"))])]:'),
    ("diacritics: an accent is folded, not dropped",
     '    if s.isascii():\n        return s',
     '    return s\n    if s.isascii():\n        return s'),
    ("diacritics: the comparison key folds",
     '    s = re.sub(r"\\([^)]*\\)", " ", _fold_diacritics(name).lower())',
     '    s = re.sub(r"\\([^)]*\\)", " ", name.lower())'),
    ("diacritics: the slug folds",
     '                  re.sub(r"[^a-z0-9]+", "-", _fold_diacritics(name).lower())).strip("-")',
     '                  re.sub(r"[^a-z0-9]+", "-", name.lower())).strip("-")'),
    # Letters with no combining mark (ø ł ß æ) come through NFKD unchanged, so a fold
    # built on NFKD alone silently misses every Scandinavian and Polish name.
    ("diacritics: the non-decomposable letters have their own table",
     '        rep = _FOLD_EXTRA.get(ch.lower())',
     '        rep = None'),
    # The prefilters are literal: a title probing for "peter" after folding must meet a
    # line folded the same way, or the line is rejected before the pattern can match.
    ("diacritics: the per-line probe source is folded",
     '    lines_lower = [_fold_diacritics(ln).lower() for ln in lines]',
     '    lines_lower = [ln.lower() for ln in lines]'),
    ("diacritics: the body token prefilter is folded",
     '    body_tokens = set(re.findall(r"\\w+", _fold_diacritics(body).lower()))',
     '    body_tokens = set(re.findall(r"\\w+", body.lower()))'),
    # Two names for one page used to unlink each other and leave nothing.
    ("diacritics: a link this run created is not stripped as a repeat",
     '                    if _credit in _created_at:',
     '                    if False:'),
    # Staged, not recorded directly: within one pass a bare mention linked early in a line
    # and a pre-existing link later in it are two mentions, and the second must still be
    # stripped. (An earlier version of this mutation removed the `.clear()` instead and was
    # reported MISSED — correctly, because that call is hygiene and changes no behaviour.)
    ("diacritics: the credit cannot be consumed by the pass that made it",
     '                _new_credits.add((_page_key, _cur_i[0]))',
     '                _created_at.add((_page_key, _cur_i[0]))'),
    ("escapes: a double-escaped \\uXXXX is decoded at the parse site",
     '    args = _decode_args(args) if isinstance(args, dict) else args',
     '    args = dict(args) if isinstance(args, dict) else args'),
    # The reading list is raw/, which heal_pages does not walk and must not rewrite — so
    # the listing decodes for DISPLAY, and the fetch decodes on the way in.
    ("escapes: the reading list decodes a captured title and excerpt",
     '    title   = _decode_stray_escapes(title)[0]\n    excerpt = _decode_stray_escapes(excerpt)[0]',
     '    pass',
     "tools/serve.py"),
    ("escapes: a fetched capture is decoded on the way to disk",
     '        text = _decode_stray_escapes(text)[0]\n        if not text:',
     '        if not text:',
     "tools/serve.py"),
    ("escapes: heal_pages decodes the pages already on disk",
     '                _unesc, _n_unesc = _decode_stray_escapes(new)',
     '                _unesc, _n_unesc = new, 0'),
    # fm_quote escapes a backslash, so a healed title is stored `\\u2019`. Matching one
    # backslash leaves the first, fm_quote re-escapes it, and heal_pages rewrites the page
    # on every startup for ever — a drift loop worse than the bug.
    ("escapes: the whole run of backslashes is consumed",
     '_STRAY_ESCAPE_RE = re.compile(r"\\\\+u([0-9a-fA-F]{4})")',
     '_STRAY_ESCAPE_RE = re.compile(r"\\\\u([0-9a-fA-F]{4})")'),
    # A lone surrogate is the input errors="replace" exists to absorb; decoding one turns
    # six harmless characters into a byte that cannot be encoded.
    ("escapes: an unsafe escape is left as text",
     '    if not ch.isprintable() or (ch.isspace() and ch != " "):\n        return ""',
     '    if False:\n        return ""'),
    ("escapes: the count is substitutions made, not matches found",
     '            if not ch:\n                return m.group(0)\n            n += 1',
     '            n += 1\n            if not ch:\n                return m.group(0)'),
    ("escapes: code spans and fenced blocks are exempt",
     '    return _map_outside_code(text, _sub)',
     '    return _sub(text)'),
    ("heading-rule: recency",
     '        elif _RECENCY_HEADING_RE.match(name):\n            bad.append((name, "names recency"))',
     '        elif False:\n            bad.append((name, "names recency"))'),
    # The qualifier is what makes a changelog; the bare noun is a legitimate standing
    # section. Anchoring the pattern with `search` instead of `match` would start refusing
    # "Recent and Historical Comparisons" and anything else with the word in it.
    ("heading-rule: recency needs a qualifier, not just the noun",
     '        elif _RECENCY_HEADING_RE.match(name):',
     '        elif _RECENCY_HEADING_RE.search(name) or name.lower() in ("controversies", "events", "news", "updates", "developments"):'),
    ("duplicate page: create_file checks the title, not just the path",
     '        if _existing and _existing != _want and not _existing.startswith("sources/"):',
     '        if False:'),
    ("duplicate page: a leading national qualifier is the same subject",
     '        if _jurisdiction_match(name, title):\n            return rel',
     '        if False:\n            return rel'),
    # "US Steel" is not "Steel". Without the two-word floor the matcher folds a company
    # into a material, and the write lands on the wrong page.
    ("duplicate page: a one-word remainder is not a jurisdiction match",
     '            if rest == short and len(short.split()) >= 2:',
     '            if rest == short:'),
    ("handback: the unread-section refusal says the draft was written blind",
     '                f"**You composed that draft without the page in front of you.** REVISE it "',
     '                f"**.** ("'),
    ("heading-rule: page title",
     '        if level > 1 and want_title and _norm_heading(name) == want_title:',
     '        if False:'),
    ("heading-rule: link in heading",
     '        elif _MD_LINK_RE.search(name):\n            bad.append((name, "contains a link"))',
     '        elif False:\n            bad.append((name, "contains a link"))'),
    ("heading-rule: duplicates (create_file)",
     '    _dupes = _heading_dupes(body)\n    if _dupes:',
     '    _dupes = _heading_dupes(body)\n    if False:'),
    ("opener required",
     '    _opener = _OPENER.get(pg_type)\n    if _opener:',
     '    _opener = _OPENER.get(pg_type)\n    if False:'),
    ("date qualifier absorption",
     '        stripped = _TRAILING_DATE_RE.sub("", name).strip(" -–—:,")',
     '        stripped = name'),
    ("dangling links are unwrapped",
     '            if display.strip() and _is_dangling(_page, link_path, index):',
     '            if False:', "tools/repair_links.py"),
    ("dangling: repointing beats unwrapping",
     # Unwrap first and a link that merely took the wrong route to a page that still
     # exists is destroyed instead of repaired.
     '            fixed     = _repair_path(_page, link_path, index)\n'
     '            if fixed:',
     '            fixed     = None\n'
     '            if fixed:', "tools/repair_links.py"),
    ("dangling: .history is not a link target",
     # rglob matches directories, and a deleted page leaves
     # wiki/.history/entities/united.md/ behind — a directory with the page's name. Let
     # it into the index and every dead link is "repaired" to point inside the history
     # store.
     '        try:\n'
     '            p.relative_to(history_dir)\n'
     '            continue          # a stored revision is a record, never a link target\n'
     '        except ValueError:\n'
     '            pass',
     '        pass', "tools/repair_links.py"),
    ("duplicate-heading refusal names the call that works",
     # Revert to the message that shipped: correct about the constraint, silent about
     # where the caller's text should go. The observed model resent the same call twice
     # and then dumped the other section's content into Overview.
     '        _existing = {_norm_heading(n) for _lvl, n in _page_section_names(body, _fm_title(frontmatter))}\n'
     '        _elsewhere = [d for d in _dupes if _norm_heading(d) in _existing]\n'
     '        if _elsewhere:',
     '        _elsewhere = []\n'
     '        if _elsewhere:'),
    ("replace_text refusal names the call that works",
     '            f"replacement text; to change what is under it, call update_section on "\n'
     '            f"{_dupes[0]!r}, or append_section to add to it."',
     '            f"replacement text."'),
    ("index blurbs carry no borrowed links",
     # The blurb is another page's prose, so its links are relative to THAT page. Copied
     # into wiki/index.md they resolve outside the wiki: 5,900 of them, regenerated on
     # every ingest, so no repair pass could ever win.
     '            return _MD_LINK_RE.sub(r"\\1", s)[:120]',
     '            return s[:120]'),
    ("repair passes leave generated files alone",
     # index.md is rewritten by _rebuild_index and log.md is append-only, and
     # _snapshot_version skips both by name — so a write to either cannot be reverted.
     '        if f.name in _GENERATED:\n            continue\n',
     '', "tools/repair_links.py"),
    ("fallback warning names the quota it is cooling on",
     # "unavailable" is one word for two situations needing opposite responses:
     # slowing down protects a per-minute limit and cannot preserve a daily one.
     '                _left, _daily = _model_cooldown_left(chain[0])',
     '                _left, _daily = 0, False'),
    ("history: the whole source slug is stored",
     # A capture slugs to 87 characters; truncating at 72 names no file, so the
     # row silently loses its link and renders as plain text.
     '                _src = _REASON_RE.sub("-", Path(_rel).stem.lower())[:120].strip("-")',
     '                _src = _REASON_RE.sub("-", Path(_rel).stem.lower())[:72].strip("-")'),
    ("history: the writing tool is recorded",
     # "ingest" does not say whether it was a whole-page regenerate or a one-line
     # fix, and those are very different things to find in fifty rows.
     '    with write_tool(fn_name if fn_name in _TOOL_LABELS else ""):\n        return fn(args) if fn else f"Unknown tool: {fn_name}"',
     '    if True:\n        return fn(args) if fn else f"Unknown tool: {fn_name}"'),
    ("history: counts are words, not lines",
     # Pages are written unwrapped, so one paragraph is one line: a rewritten
     # paragraph reported "+1 -1" and looked like a typo fix.
     '        b = _re_words.findall(before)\n        a = _re_words.findall(after)',
     '        b = before.splitlines()\n        a = after.splitlines()'),
    ("history: empty filename slots are placeheld",
     # Skip an empty slot and every later part shifts left, so the tool parses as
     # the source.
     '        if _why or _src or _tool:\n            _suffix += f"__{_why or \'-\'}"',
     '        if _why:\n            _suffix += f"__{_why}"'),
    ("history: rows name the sections that changed",
     '            if nm and nm not in seen:',
     '            if False:'),
    ("history: an ingest records which source it folded in",
     '        if _why == "ingest":',
     '        if False:'),
    ("history: the page title is not a section",
     # The H1 is not a section anywhere else either, and a row claiming the page
     # own name as a changed heading is noise on every title fix.
     '            m = re.match(r"^#{2,6}[ \\t]*(\\S.*?)[ \\t]*$", line)',
     '            m = re.match(r"^#{1,6}[ \\t]*(\\S.*?)[ \\t]*$", line)'),
    ("done(): the ingested flag is derived, not asked for",
     # An optional boolean twenty rounds after the work, with no feedback when it
     # is forgotten and the only consequence on a page the model never sees: the
     # article sits unwikified in the reading list.
     '    ingested = "1" if (args.get("ingested") or _derived) else "0"',
     '    ingested = "1" if args.get("ingested") else "0"'),
    # The repoint prefilter cannot be mutation-tested for its PRESENCE — removing it
    # makes merge_page and rename_page slower and not wrong. What these two mutate is its
    # CORRECTNESS, as the realistic copy-paste bug: prefiltering on the wrong page's name.
    # A prefilter that is too aggressive leaves a link to a DELETED page.
    # Retaining the compiled patterns across a rebuild cannot be mutated for its
    # PRESENCE — clearing them makes the autolinker slower and not wrong. These mutate the
    # two halves that ARE catchable: the prune that keeps them bounded, and the one cache
    # that must still be rebuilt because it reads frontmatter rather than the title.
    ("autolink: a rebuild prunes patterns for titles that are gone",
     "    _surviving = {t for t, _ in raw}",
     "    _surviving = {t for t, _ in raw} | set(_title_regex_cache)"),
    ("autolink: no_autolink is rebuilt from frontmatter, never retained",
     "    _no_autolink_titles = set()",
     "    _no_autolink_titles = _no_autolink_titles or set()"),
    ("merge: the repoint prefilter tests the LOSER's filename",
     "    _loser_name = loser.name.lower()",
     "    _loser_name = surv.name.lower()"),
    ("rename: the repoint prefilter tests the SOURCE's filename",
     "    _src_name = src.name.lower()",
     "    _src_name = dst.name.lower()"),
    ("merge: generated pages are not repointed",
     # Patching index.md is undone by the rebuild seconds later; patching log.md
     # rewrites what the log says happened, and neither can be reverted.
     '        if f.resolve() == _loser_resolved or is_generated_page(f):',
     '        if f.resolve() == _loser_resolved:'),
    ("rename: generated pages are not repointed",
     # The logic moved into agent.rename_page, which is the whole reason a route and a
     # unit test can reach it — so the anchor moved with it.
     "        if page.resolve() == src or is_generated_page(page):",
     "        if page.resolve() == src:"),
    ("merge: the subject's names are folded before comparing",
     # Without it, merging two pages for one hospital is refused because each
     # sentence uses that page's own name for it — blocking the cleanup that the
     # naming mismatch made necessary in the first place.
     '        return _subject_re.sub("\\u00absubject\\u00bb", n) if _subject_re else n',
     '        return n'),
    ("resolver: a spelled-out name finds its initialised page",
     # Without it, done() demands a page that exists under an initialised title,
     # lookup_titles confirms the demand, and the model makes a duplicate.
     '        if _initialism_match(name, title):\n            return rel',
     '        if False:\n            return rel'),
    ("source list: a lowercased entity list is refused",
     # Each row becomes a page title in Step 5, and a source page cannot be edited
     # afterwards, so the form is permanent.
     # Inverted now (the check `continue`s past a clean list), so "never refuse" is
     # `if True` rather than `if False`.
     '            if not (len(_alpha) >= 2 and len(_lower) * 2 > len(_alpha)):',
     '            if True:'),
    ("autolink: a prose bullet is not a lookup row",
     # "## Claims" is full sentences in bullet form; always-link there repeats a
     # title in every claim, which is what once-per-section exists to stop.
     '        return len(_MD_LINK_RE.sub(r"\\1", re.sub(r"^\\s*(?:[-*+]|\\d+[.)])\\s*", "", ln))) <= 60',
     '        return True'),
    ("autolink: the upgrade never starts inside another link",
     # Without the balance check a shorter title steals the tail of a longer
     # title's link and manufactures the malformed [[a](b)](c) shape.
     '                    _depth = 0\n                    for _k, _ch in enumerate(m.group(0)):',
     '                    _depth = 99\n                    for _k, _ch in enumerate(m.group(0)):'),
    ("autolink: typographic variants match",
     # A curly apostrophe in the page and a straight one in the title silently
     # skipped one name in a list where every other name linked.
     '    return "".join(_FLEX_CHARS.get(ch) or re.escape(ch) for ch in word)',
     '    return re.escape(word)'),
    ("autolink: the per-line probe is punctuation-free",
     # A word carrying the other spelling is never found by a plain substring test,
     # so the probe would reject the line before the flexible pattern ran.
     # It is DERIVED from the cached folded token set now, so the mutation puts back the
     # whitespace-word form rather than the old findall.
     '        _probe = max(needed, key=len, default="")',
     '        _probe = max(title.lower().split(), key=len, default="")'),
    ("autolink: group 1 consumes a malformed [[a](b)](c) whole",
     # The growth engine. The plain pattern eats "[[a](b)" and leaves "](c)", so
     # the scanner meets that path as bare text, links the title inside it, and the
     # link gains a layer on every pass.
     '_LINK_G1 = r"\\[(?:[^\\[\\]]|\\[[^\\]]*\\])*\\]\\([^)]*\\)"',
     '_LINK_G1 = r"\\[[^\\]]*\\]\\([^)]*\\)"'),
    ("autolink: a short link inside a longer title is upgraded",
     # Group 1 wins at every position, so once "[New York University](x) Langone
     # Health" exists no later pass can fix it — the linked span starts the phrase,
     # so group 2 is never reached there.
     '            if _upgrade not in (None, _UPGRADE_PENDING) and "](" in line:',
     '            if False:'),
    ("template assumption: update_section names the page's other sections",
     # The model guesses "Overview" from the template without reading. A guess that
     # MISSES already gets the full list; a guess that HITS got the section and
     # nothing else, so material was merged into Overview with nothing to notice a
     # better home existed — and the hit is the common case.
     # Three sites build this list, so the anchor carries the next line: the one that
     # matters here is the unread-section refusal's, and an ambiguous anchor is STALE.
     '        _others = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))\n'
     '                   if _norm_heading(n) != _norm_heading(section)]\n'
     '        _elsewhere = (',
     '        _others = []\n        _elsewhere = ('),
    ("template assumption: append_section reports what it created beside",
     # Asked for the template's "Positions" on a page calling it "Political
     # Stances", it made a second section for one subject. _heading_dupes cannot
     # see that, because the names differ.
     '        _existing = [n for _lvl, n in _page_section_names(body, _fm_title(frontmatter))]',
     '        _existing = []'),
    ("handback: the refusal forbids the re-read",
     # Handing the content back is half the job. Without this clause an observed
     # ingest called read_section for the text it had just been given — a whole
     # round and a pacing window, to fetch what it was already holding.
     '"into it and call update_section again — do NOT call read_section first.\\n\\n"',
     '"into it and call update_section again.\\n\\n"'),
    ("handback: the payload is delimited",
     # A bare body blends into the prose of the refusal.
     'f\'<section path="{path}" name="{section}">\\n\'\n'
     '            f\'{_section_handback(path, section, heading, old_text)}\\n</section>\'',
     'f"{_section_handback(path, section, heading, old_text)}"'),
    ("paths: group 1 consumes bare relative paths",
     # The one that actually bit: "../sources/backgammon-wikipedia.md" in prose had
     # its titles linked inside it, and group 1 then protected the damage forever.
     '            r"(" + _LINK_G1 + r"|" + _BARE_URL + r"|" + _BARE_PATH',
     '            r"(" + _LINK_G1 + r"|" + _BARE_URL'),
    ("nested repair: never invent a directory target",
     # The old fallback truncated at the first '[' and produced "[X](../sources)",
     # which resolves — so lint went quiet while the real target was gone.
     'title map to do it properly.\n    return m.group(0)',
     'title map to do it properly.\n    return f"[{link_text}](" + bad_url[:bad_url.index(\'[\')].rstrip(\'/\') + ")"', "tools/repair_links.py"),
    ("urls: group 1 consumes bare URLs",
     # Without this a title appearing in a URL path gets linked inside the URL,
     # breaking the URL and linking a page the sentence was not about.
     '            r"(" + _LINK_G1 + r"|" + _BARE_URL + r"|" + _BARE_PATH',
     '            r"(" + _LINK_G1 + r"|" + _BARE_PATH'),
    ("urls: mangled ones are healed",
     # Prevention alone leaves every page that already carries one broken forever,
     # since group 1 protects the damage.
     '    body, _healed = _MANGLED_URL_RE.subn(_heal_mangled, body)',
     '    _healed = 0'),
    ("repeat links: section resets the first mention",
     # Without the reset a title links once per PAGE. On a 136KB page that leaves
     # everything below the first section with no navigation at all.
     '        _sec_of.append(_sec_n)',
     '        _sec_of.append(0)'),
    ("repeat links: lookup rows always link",
     # A source page's ## Entities and a Timeline are lookup tables read out of order.
     '    is_listish = [_is_lookup_row(ln) for ln in lines]',
     '    is_listish = [False for ln in lines]'),
    ("repeat links: existing repeats are unlinked",
     # Without this the rule applies only to newly written text, and the ~9,000 pages
     # written under the old rule keep every repeat forever.
     '                if _seen_key[0] in _linked_here:',
     '                if False:'),
    ("repeat links: only unlink what the autolinker wrote",
     # Drop the display-text check and a hand-written alias link,
     # "[the disease](../concepts/measles.md)", gets stripped to plain text.
     '                if frozenset(_WORD_RE.findall(\n'
     '                        _fold_diacritics(inner.group(1)).lower())) != _title_toks:\n'
     '                    return m.group(1)',
     '                if False:\n'
     '                    return m.group(1)'),
    ("timeline: loose bullet parsing",
     # Narrow the reader back to the exact shape the renderer emits. A hand-written
     # `- 2026-08: ...` then goes unrecognised, is filed as prose, and the same fact is
     # written again beneath it.
     # The empty `()` keeps the group count at three, so the mutation tests the reader's
     # generosity rather than renumbering the text group out from under _parse_timeline.
     r'''    r"^[-*][ \t]*(?:\*\*|__)?[ \t]*(\d{4}(?:-\d{2}){0,2})(?![-\d])" + _TL_RANGE +
    r"[ \t]*(?:\*\*|__)?[ \t]*"''',
     r'    r"^[-*][ \t]*\*\*(\d{4}(?:-\d{2}){0,2})\*\*()[ \t]*"'),
    ("timeline: date consumed whole",
     # Without the guard the engine backtracks 2026-09-12 to 2026-09 and reads "-12" as
     # the separator. Anchored through `+ _TL_RANGE` because the range alternative carries
     # the same date pattern, so the bare string now appears twice.
     '(\\d{4}(?:-\\d{2}){0,2})(?![-\\d])" + _TL_RANGE',
     '(\\d{4}(?:-\\d{2}){0,2})" + _TL_RANGE'),
    ("timeline: restatements are folded",
     '    rendered = _render_timeline(_tl_dedupe(entries))',
     '    rendered = _render_timeline(entries)'),
    ("timeline: every write path normalizes",
     '    content = normalize_timeline(content)\n    # A source page is written once and is immutable afterwards, so its lookup lists are\n    # ordered here or never. (heal_pages covers the ones written before this existed.)\n    content = sort_lookup_lists(content)\n    content = _inject_sources_section(content, p)',
     '    # A source page is written once and is immutable afterwards, so its lookup lists are\n    # ordered here or never. (heal_pages covers the ones written before this existed.)\n    content = sort_lookup_lists(content)\n    content = _inject_sources_section(content, p)'),
    ("timeline: a fuller wording replaces the restatement it absorbs",
     '    if [(d, t) for d, t, _ in _merged] == [(d, t) for d, t, _ in _kept]:',
     '    if len(_merged) == len(_kept):'),
    ("timeline sorts rather than appends",
     '    return "\\n".join(f"- **{d}** — {t}" for d, t, _ in\n'
     '                      sorted(entries, key=lambda e: (_tl_sort_key(e[0]), e[2])))',
     '    return "\\n".join(f"- **{d}** — {t}" for d, t, _ in entries)'),
    ("update_file writes the body it validated",
     '    content, _renamed, _collided = _absorb_date_qualifiers(content, _disk_body, _title)\n'
     '    _new_body = _re.sub(r"^---\\s*\\n.*?\\n---\\s*\\n", "", content, flags=_re.DOTALL)',
     '    _new_body, _renamed, _collided = _absorb_date_qualifiers(_new_body, _disk_body, _title)'),
    ("read_file dispatch keeps offset=0 distinct from absent",
     '        int(a["offset"]) if str(a.get("offset", "")).strip() not in ("", "None") else -1),',
     '        int(a.get("offset", 0) or 0)),'),
    ("wiki_pages resolves WIKI_DIR at call time",
     '    root = root if root is not None else WIKI_DIR',
     '    root = root if root is not None else _WIKI_DIR_AT_IMPORT'),
    ("read_section not-found hides the page's own H1",
     '        if name.lower() in skip or len(m.group(1)) == 1:',
     '        if False:'),
    ("promote_openers refuses to invent a missing lead",
     '        if len(lead) < 40:',
     '        if False:'),
    ("root-run tools hand new dirs to the server user",
     '    for new in reversed(missing):\n        _inherit_owner(new)',
     '    for new in reversed(missing):\n        pass'),
    ("page title comes from frontmatter, not the slug",
     '    return _fm_title(text) or (stem.replace("-", " ").title() if stem else "")',
     '    return stem.replace("-", " ").title() if stem else ""'),
    ("create_file writes the page's H1",
     '    body_text = ensure_h1(body_text, title)',
     '    body_text = body_text'),
    ("ensure_h1 does not mistake '## Section' for an H1",
     'r"\\A\\s*#(?!#)[ \\t]+(\\S[^\\n]*?)[ \\t]*\\n"',
     'r"\\A\\s*#[ \\t]*(\\S[^\\n]*?)[ \\t]*\\n"'),
    ("rename_section refuses to merge two populated sections",
     '        if len(droppable) != len(others):',
     '        if False:'),
    ("allow_shrink is opt-in, not the default",
     '    if not _allow_shrink and _old_cmp >= 800 and _new_cmp < _old_cmp * 0.6:',
     '    if False:'),
    ("merge_page refuses while the loser still says something new",
     '    if detail and not force:',
     '    if False:'),
    ("deprecated pages leave the title map",
     '            if title and not deprecated:',
     '            if title:'),
    ("history records why each change happened",
     '        _suffix = ""\n        if _why or _src or _tool:\n            _suffix += f"__{_why or \'-\'}"',
     '        _suffix = ""\n        if False:\n            pass'),
    ("a version is labelled by what created it, not what replaced it",
     '        maker = revs[i - 1] if i > 0 else None',
     '        maker = revs[i]'),
    ("the newest write's label lands on the current page",
     '        rows.append({"current": True, "id": None,\n'
     '                     "when": revs[-1]["when"].strftime("%Y-%m-%d %H:%M:%S"),\n'
     '                     "why": revs[-1]["why"], "source": revs[-1]["source"],',
     '        rows.append({"current": True, "id": None,\n'
     '                     "when": "", \n'
     '                     "why": "", "added": a, "removed": r,'),
    ("create_file reports every problem, not the first",
     '    if _problems:\n        if len(_problems) == 1:',
     '    if _problems:\n        _problems = _problems[:1]\n        if len(_problems) == 1:'),
    ("read-before-write on update_file",
     '_WIKI_READ_LIMIT = 20_000',
     '_WIKI_READ_LIMIT = 20_000_000'),
    # A tag is one string however the model wrapped it. The backtick is the character
    # that mattered: the model writes a tag name as markdown code, and _collect_tags
    # feeding it back made one page's habit the wiki's vocabulary.
    ("tag: backtick is a wrapper",
     '_TAG_WRAP = "\\"\'`“”‘’ \\t"',
     '_TAG_WRAP = "\\"\'“”‘’ \\t"'),
    ("tag: update_file normalizes the line it is given",
     '            if _canon != _tags_m.group(0):',
     '            if False:'),
    ("tag: heal_pages repairs pages already on disk",
     '                    if _canon != _tg.group(0):',
     '                    if False:'),
    # Frontmatter scalars: one reading, one rendering. A backticked title was
    # invisible to the autolinker, and quoting without escaping made two readers
    # disagree about the same page's title.
    ('fm: backticks out of a scalar',
     '    v = v.replace("`", "")',
     '    v = v'),
    ('fm: strip matched wrapper pairs only',
     '    while len(v) >= 2 and v[0] == v[-1] and v[0] in "\\"\'`":\n        v = v[1:-1].strip()',
     '    v = v.strip("\\"\'`")'),
    ('fm: escape on write',
     '    return \'"\' + str(value).replace("\\\\", "\\\\\\\\").replace(\'"\', \'\\\\"\') + \'"\'',
     '    return \'"\' + str(value) + \'"\''),
    ('fm: heal a malformed title line',
     '                    if _canon_t != f"title: {_ti.group(1).strip()}":',
     '                    if False:'),
    # The outline has to name the route that fits the job. It used to warn only
    # when a page was too large to rewrite, and say nothing when it wasn't — so a
    # reorganize was steered into per-section rewrites the 40% guard refuses.
    ('outline: names the whole-page route when it is available',
     "            _rewritable = total <= output_budget_chars() // 2",
     '            _rewritable = False'),
    ('outline: says why a reorganize is not per-section',
     '                f"page: this moves material BETWEEN sections, so it cannot be done as a "',
     '                f"page: "'),
    # A history row that caps its section list without saying so read as a
    # four-section edit on a write that had deleted a dozen.
    ('history: the changed-section list is not silently capped',
     '        return names[:limit] if limit else names',
     '        return names[:limit] if limit else names[:4]'),
    # A section written `# Name` is invisible to every listing — including the
    # outline an agent plans a reorganization from.
    ('h1-demote: only a stray level-1 heading, not the page title',
     '        if len(m.group(1)) == 1 and _norm_heading(m.group(2)) != norm_title:',
     '        if len(m.group(1)) == 1 :'),
    ('h1-demote: a fenced code block is not headings',
     '        if stripped.startswith("```") or stripped.startswith("~~~"):',
     '        if False:'),
    ('h1-demote: heal_pages applies it',
     '                    if _demoted:',
     '                    if False:'),
    # A section list that arrives in the refusal arrives after the decision. The
    # page's shape has to be where the agent is still choosing what to write.
    ("lookup: names each page's sections",
     '            found.append(f"  - {n} → wiki/{rel}{note}{_page_shape(rel)}{_dn}")',
     '            found.append(f"  - {n} → wiki/{rel}{note}{_dn}")'),
    # A wiki legitimately holds "Midterm Elections" AND "2026 Midterm Elections". Nothing
    # else relates the two — the resolver routes each exact name to its own page and the
    # duplicate report does not group them, both on purpose — so this row is the only
    # place the pair reaches the model, on the call where it picks where to write.
    ("lookup: a dated sibling of this name is named on the row",
     '            _dn = _dated_note(n, rel)',
     '            _dn = ""'),
    ("lookup: a dated sibling is named on a CREATE row too",
     '        _dn = _dated_note(n, "")',
     '        _dn = ""'),
    # A year in the MIDDLE of a title belongs to the name. Stripping it would relate
    # "Treaty of 1818 Boundary Commission" to a "Treaty of Boundary Commission" page.
    ("lookup: a dated sibling needs a letter left after the year",
     "            if any(c.isalpha() for c in out):",
     "            if True:"),
    # aliases / no_autolink / deprecated: the three frontmatter fields that had no
    # non-rewrite exit, so on a page past the rewrite size the remedies this project
    # documents for a bleeding title or a bad alias were unreachable.
    ("fields: an alias already owned by another page is refused",
     "        clash = [(a, taken[a.lower()]) for a in add if a.lower() in taken]",
     "        clash = []"),
    ("fields: an immutable page is refused",
     '        out["error"] = why\n        return out\n    content = p.read_text(encoding="utf-8", errors="replace")\n    title, aliases',
     '        pass\n    content = p.read_text(encoding="utf-8", errors="replace")\n    title, aliases'),
    ("fields: the page's own title is not added as an alias of itself",
     '        own = {(title or "").lower()}',
     "        own = set()"),
    ("fields: clearing a flag removes the field rather than writing false",
     '            new = _drop_fm_field(new, _field)',
     '            new = _set_fm_field(new, _field, f"{_field}: false")'),
    ("fields: the route is reachable from the tool dispatch",
     '        r = client.post("/api/mcp/curate/fields", path=args.get("path", ""), **_kw)',
     '        raise ApiError("set_page_fields is not wired up")',
     "tools/mcp_server.py"),
    # The diagnostic that finds common-word titles. Its value is entirely in not
    # crying wolf — a report that flags every page is one nobody reads.
    ('bleeding: a page does not report its own title',
     '                    if any(r == rel for _t, r in cands[key]):',
     '                    if False:',
     'tools/bleeding_titles.py'),
    ('bleeding: headings are not linkable, so not counted',
     '            if re.match(r"^\\s*#{1,6}\\s", line):',
     '            if False:',
     'tools/bleeding_titles.py'),
    ('bleeding: an existing link is not counted twice',
     '        bare = _MD_LINK_RE.sub(" ", body)',
     '        bare = body',
     'tools/bleeding_titles.py'),
    ('bleeding: a concept page is not a bug report',
     '    bleeds = [r for r in keep if _is_bleed(r)]',
     '    bleeds = keep',
     'tools/bleeding_titles.py'),
    # A cross-directory move. Both halves were found while answering "are entities and
    # concepts the same thing?" — the tool recommended for the fix had two defects.
    # These four moved into agent.rename_page along with everything else in that script,
    # so they are agent.py mutations now. The reporting ones are no longer `print` calls:
    # the library returns the finding and the CLI spells it, which is the split that
    # stopped the logic being unreachable in-process.
    ('rename: a cross-directory move carries the type: field',
     '            new_text = re.sub(r"^type:[ \\t]*\\S+[ \\t]*$", f"type: {want_type}",\n'
     '                              new_text, count=1, flags=re.MULTILINE)',
     '            pass'),
    ('rename: the type change is reported, not silent',
     '            out["type_changed"] = (tm.group(1), want_type)',
     '            pass'),
    ('rename: a stale opener after a type change is reported',
     '                out["notes"].append(\n'
     '                    f"the page still opens with \'## {wrong}\'; a {want_type} page wants "',
     '                _unused = (\n'
     '                    f"the page still opens with \'## {wrong}\'; a {want_type} page wants "'),
    ('rename: history dirs inherit ownership instead of mkdir(parents=True)',
     '        _mkdir_inheriting(hist_dst.parent)',
     '        hist_dst.parent.mkdir(parents=True, exist_ok=True)'),
    # The type: field is no longer trusted, so three places stopped depending on it.
    ('heal: a type that disagrees with its directory is healed',
     '                        new = _set_fm_field(new, "type", f"type: {_want}")\n'
     '                        n_fm += 1\n'
     '                        result["types_healed"] = result.get("types_healed", 0) + 1',
     '                        pass'),
    ('heal: the directory decides, never the other way round',
     '                    _want = _DIR_PAGE_TYPE.get(f.parent.name)',
     '                    _want = None'),
    ('heal: a stale opener after a type heal is reported',
     '                            result.setdefault("stale_openers", []).append(rel)',
     '                            pass'),
    ('heal: a type heal does not rewrite the page opener',
     # The guard is that nothing here touches headings. Breaking it means renaming one,
     # which a test must notice, or a metadata sweep can silently edit content.
     '                        _op = _OPENER.get(_want)',
     '                        new = new.replace("## Definition", "## Overview"); _op = None'),
    ('bleeding: a mid-sentence capital marks the title as a name',
     '        if r["cap_mid"] >= args.min_cap_mid:\n'
     '            return True                      # the text says it is a name',
     '        if False:\n'
     '            return True                      # the text says it is a name',
     'tools/bleeding_titles.py'),
    ('bleeding: a sentence-initial capital is not counted',
     '                        if _pre and not re.search(r"[.!?:;]$|^\\s*[-*+>]$", _pre):',
     '                        if True:',
     'tools/bleeding_titles.py'),
    ('bleeding: no textual evidence falls back to the type field',
     '        return r["type"] not in ("concept", "?")   # no evidence: fall back to the field',
     '        return False',
     'tools/bleeding_titles.py'),
    # rename_page's messages, which are the only guidance its callers get.
    ('rename: a bad slug is refused with the corrected one',
     '        fix = re.sub(r"[^a-z0-9]+", "-", dst.stem.lower()).strip("-")',
     '        fix = ""'),
    ('rename: says when the title is left unchanged',
     '    if not new_title:\n        out["title_unchanged"] = True',
     '    if False:\n        out["title_unchanged"] = True'),
    # A short page is handed back whole, which also stops the same page being
    # refused once per section.
    ('handback: a short page comes back whole',
     '        if _full_len <= _WIKI_READ_LIMIT:',
     '        if False:'),
    ('handback: full read coverage is credited',
     '            _cov[wiki_rel] = max(_cov.get(wiki_rel, 0), _full_len)',
     '            pass'),
    # lookup_titles must not send the agent off to read first: that is never
    # cheaper and is a round dearer on a long page.
    # The marker that decides the route. Wrong for a long page it sends the
    # agent to read_file for an outline it cannot use, and costs a round.
    # One answer for "how do I reach this page to write to it", shared by lookup_titles,
    # create_file's worklist handback and done()'s refusal. They had three copies and the
    # copies disagreed on a large page.
    ('route: the read route matches the page size',
     '    elif size and size <= _WIKI_READ_LIMIT:',
     '    elif size:'),
    # The legend quotes the per-page phrases rather than restating them, so a route cannot
    # be marked on a row with nothing explaining it.
    # A fetch gets JSON back even when refused. A 302 to the login page is followed
    # transparently by fetch, so resp.json() met <!DOCTYPE and the user saw
    # "JSON.parse: unexpected character at line 1 column 1" with their article unsaved.
    ('auth: a fetch is answered with JSON, not a redirect',
     '    if _wants_json():\n        where = url_for("setup") if setup else url_for("auth_login")',
     '    if False:\n        where = url_for("setup") if setup else url_for("auth_login")',
     'tools/serve.py'),
    # ...and a browser NAVIGATION must still redirect, or nobody can log in.
    ('auth: a navigation still redirects to the login page',
     '    if request.headers.get("X-Requested-With") == "fetch":\n        return True',
     '    if True:\n        return True',
     'tools/serve.py'),
    ('auth: the client recognises an HTML page instead of parsing it',
     "      if (/^\\s*<(!doctype|html)/i.test(body)) {",
     "      if (false) {",
     'tools/templates/base.html'),
    # An empty textarea reads as an empty file, and saving it wrote the article away.
    ('inbox: a textarea that was never loaded cannot be saved',
     "  if (textarea.dataset.loaded !== '1') {",
     "  if (false) {",
     'tools/templates/inbox.html'),
    # The log could not say which route went out — the tool result is truncated there and
    # the routes are the part that is cut — so "did it follow the route" was unanswerable
    # from a production log.
    # A 500 is not an expired session, and telling the user to sign in again is a move
    # that cannot fix it (principle 4, in the UI).
    # Code is not prose. `container.exe` came out as `[container](…).exe`, and a ```sh
    # block came out with links in a command the reader copies into a terminal.
    # A comma in a title is optional in the text. Without it the long title missed and the
    # shorter PARENT matched, so a sentence about a campus linked to the whole system — a
    # wrong link that resolves, which nothing reports.
    ('autolink: a comma in a title is optional in the text',
     '_FLEX_CHARS[","] = ",?"',
     '_FLEX_CHARS[","] = ","'),
    ('autolink: a code span is protected like a link',
     '            + r"|" + _CODE_SPAN + r")"',
     '                + r")"'),
    ('autolink: a fenced block is skipped',
     '            if is_heading[i] or is_fenced[i]:',
     '            if is_heading[i]:'),
    ('autolink: a fence closes only on its own character',
     "            if m and m.group(1)[0] == _fence[0] and len(m.group(1)) >= len(_fence):",
     "            if m:"),
    ('autolink: a hash inside a fence is not a heading',
     '    is_heading = [h and not f for h, f in zip(is_heading, is_fenced)]',
     '    is_heading = list(is_heading)'),
    # Prevention alone freezes the damage: group 1 protects a link once it is in a span.
    ('autolink: links already written inside code are flattened',
     '    body, _code_healed = _unlink_in_code(body)',
     '    body, _code_healed = (body, 0)'),
    # ...but only the autolinker's own shape, so a markdown example in a code span lives.
    ('autolink: healing code spans spares a real markdown example',
     r'_CODE_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(((?:\.{1,2}/)*(?:[\w.\-]+/)*[\w.\-]+\.md)\)")',
     r'_CODE_LINK_RE = re.compile(r"\[([^\]\n]*)\]\(([^)]*)\)")'),
    # The wiki page editor had NO test at all until a user hit a JSON.parse error in it.
    # Three paragraphs of normally-indented HTML produced ELEVEN blank-looking lines:
    # handle_data appends the whitespace BETWEEN tags, which \n{3,} cannot match.
    ('fetch: whitespace-only lines are emptied before blank runs are collapsed',
     '        text = re.sub(r"[ \\t]+(?=\\n)|[ \\t]+$", "", "".join(parser.parts))',
     '        text = "".join(parser.parts)',
     'tools/serve.py'),
    ('reader: the view tidies text already on disk',
     '    body = _tidy_for_reading(body)',
     '    body = (body or "").strip()',
     'tools/serve.py'),
    ('reader: indented content is left alone, because it is a code block',
     '    body = re.sub(r"[ \\t]+(?=\\n)|[ \\t]+$", "", body or "")',
     '    body = "\\n".join(l.strip() for l in (body or "").splitlines())',
     'tools/serve.py'),
    # Search greps the whole wiki, so a slow one was indistinguishable from a broken one:
    # the popup kept showing the PREVIOUS query's results while the new one ran.
    ('search: a slow search says it is working',
     "      box.innerHTML = '<div class=\"search-busy\"><div class=\"search-spinner\"></div>'",
     "      box.innerHTML = '<div class=\"search-busy\">'",
     'tools/templates/wiki.html'),
    ('search: a failed search says so instead of leaving stale results',
     '      box.innerHTML = `<div class="search-error">Search failed: ${searchEsc(e.message)}</div>`;',
     '      box.innerHTML = ``;',
     'tools/templates/wiki.html'),
    ('search: the error text is escaped',
     '    .replace(/&/g, \'&amp;\').replace(/</g, \'&lt;\').replace(/>/g, \'&gt;\')\n    .replace(/"/g, \'&quot;\');',
     '    ;',
     'tools/templates/wiki.html'),
    # A gigabyte of nginx access log filled the disk, and this code wrote it: /chat/status
    # was polled every 2s on every page with no visibility check.
    ('poll: the queue poller backs off when nothing is running',
     "        schedule(busy ? BUSY_MS : IDLE_MS);",
     "        schedule(BUSY_MS);",
     'tools/templates/base.html'),
    ('poll: the queue poller skips a hidden tab',
     "      if (document.hidden) { schedule(_every); return; }   // nobody is looking",
     "      if (false) { schedule(_every); return; }",
     'tools/templates/base.html'),
    ('poll: the inbox poller backs off when nothing is running',
     "    schedule(anythingRunning() ? BUSY_MS : IDLE_MS);",
     "    schedule(BUSY_MS);",
     'tools/templates/inbox.html'),
    # Three long articles failed while short notes went through; the number that tests
    # that correlation was shown to nobody.
    ('client: a failure reports how big the request was',
     "      const _size = _sent ? ' The request was ' + _sent.toLocaleString() + ' bytes.' : '';",
     "      const _size = '';",
     'tools/templates/base.html'),
    # The on-screen message claimed "the server log has the traceback" for any 5xx,
    # including a proxy's HTML page, which means the app never ran. A user looked where it
    # said and found nothing.
    ('client: an HTML 5xx is not blamed on the application',
     "      if (/^\\s*<(!doctype|html)/i.test(body)) {",
     "      if (false) {",
     'tools/templates/base.html'),
    # Werkzeug's access line is what makes an empty log mean "never arrived".
    ('serve: werkzeug logs to the application log file',
     '    wz.addHandler(fh)',
     '    pass',
     'tools/serve.py'),
    # Nine test stories were written into the repo's real raw/ and committed. The suite
    # was green: nothing checked either the write or the commit.
    ('harness: a write to the real raw/ or wiki/ fails the test that made it',
     '            if after != before:',
     '            if False:',
     'tests/harness.py'),
    # The browser route failed for one user on one article and there was no other way in.
    ('add_story: input is decoded tolerantly, like every other capture path',
     '    content = data.decode("utf-8", errors="replace").strip()',
     '    content = data.decode("utf-8").strip()',
     'tools/add_story.py'),
    ('add_story: an existing file is refused, never overwritten',
     '    if dest.exists():',
     '    if False:',
     'tools/add_story.py'),
    ('add_story: a reading-time line is not mistaken for the headline',
     "        if re.match(r\"^[\\d\\s–—-]+\\s*(min|minute|hour)\", line, re.I):",
     '        if False:',
     'tools/add_story.py'),
    # Found by another session, fuzzing /inbox/add: pasted text carrying a lone UTF-16
    # surrogate (half an emoji from a truncated copy) made the utf-8 write raise, and the
    # 500 took the whole story with it. JSON permits a lone surrogate; utf-8 does not.
    # Guards shipped without mutations, so these are the proof the tests hold them.
    ('atomic_write: a lone surrogate does not lose the write',
     '        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:',
     '        with os.fdopen(fd, "w", encoding="utf-8") as f:'),
    ('inbox_add: an overlong filename is trimmed to what the filesystem allows',
     '        name = stem[:100] + ("." + ext if ext else "")',
     '        name = stem + ("." + ext if ext else "")',
     'tools/serve.py'),
    ('inbox_add: a non-string body is coerced rather than crashing',
     '    content = str(data.get("content") or "").strip()',
     '    content = (data.get("content") or "").strip()',
     'tools/serve.py'),
    # A background fetch landing after the user pasted their own text replaced it.
    ('fetch_and_patch: a page edited while fetching keeps the edit',
     '            if expect_body is not None and body.strip() != expect_body.strip():',
     '            if False:',
     'tools/serve.py'),
    ('inbox_add: punctuation-only content is not saved as a dotfile',
     "        name = f\"{slug or 'note-' + _stamp}.txt\"",
     '        name = f"{slug}.txt"',
     'tools/serve.py'),
    ('inbox_add: a pasted note goes through _atomic_write',
     '    _atomic_write(dest, content)\n    return {"ok": True, "filename": dest.name, "item"',
     '    dest.write_text(content, encoding="utf-8")\n    return {"ok": True, "filename": dest.name, "item"',
     'tools/serve.py'),
    ('fetch_and_patch: the title it adopts is escaped',
     '                    lines.append(f"{k}: {fm_quote(str(v))}" if k == "title"',
     '                    lines.append(f\'{k}: "{v}"\' if k == "title"',
     'tools/serve.py'),
    ('wiki_save: the write goes through _atomic_write',
     '    begin_write_scope()   # this edit gets its own history revision, even on a reused thread\n    with write_reason("user edit"):',
     '    begin_write_scope()\n    with write_reason("ingest"):',
     'tools/serve.py'),
    ('wiki_save: a missing page is refused',
     '    if not p.exists():\n        return {"error": "Page not found"}, 404',
     '    if False:\n        return {"error": "Page not found"}, 404',
     'tools/serve.py'),
    ('wiki_save: the saved page is autolinked',
     '        log.info("wiki_save %s: %s", rel, _autolink({"path": f"wiki/{rel}"}))',
     '        log.info("wiki_save %s", rel)',
     'tools/serve.py'),
    ('client: a 5xx is not reported as a sign-out',
     # The HTML-body branch no longer ORs the status in; the 5xx test inside it is the
     # guard, and without it an HTML 502 falls through to "you may have been signed out".
     "        if (resp.status >= 500) {\n          throw new Error('HTTP ' + resp.status + ' from something in front of the '",
     "        if (false) {\n          throw new Error('HTTP ' + resp.status + ' from something in front of the '",
     'tools/templates/base.html'),
    # raw/ writes bypass _atomic_write, so a root-owned file surfaces as a bare 500 with
    # the cause only in the traceback.
    ('inbox_edit: a write that fails names the file and the reason',
     '        return _inbox_edit_write(p, content)\n    except OSError as e:',
     '        return _inbox_edit_write(p, content)\n    except _NeverRaised as e:',
     'tools/serve.py'),
    ('serve: an unhandled crash answers a fetch in JSON',
     '    log.exception("unhandled error serving %s %s", request.method, request.path)',
     '    log.debug("x")',
     'tools/serve.py'),
    ('serve: an HTTPException is not reported as a crash',
     '    if isinstance(e, HTTPException):\n        return e',
     '    if False:\n        return e',
     'tools/serve.py'),
    ('serve: a promoted .url title is escaped, not interpolated',
     "        fm = f'---\\ntitle: {fm_quote(title)}\\n'",
     "        fm = f'---\\ntitle: \"{title}\"\\n'",
     'tools/serve.py'),
    ('route: the handed-out route is recorded',
     '    _ctx()._routes_given[rel] = (key, size)',
     '    pass'),
    ('route: a read that ignores the route is logged',
     '    log.warning("route not taken: %s is %d chars, routed to %s, but %s was called",',
     '    log.debug("x",'),
    ('route: following the route logs nothing',
     '    if want == tool:\n        return',
     '    if False:\n        return'),
    ('route: the legend quotes the phrase it explains',
     "    f\"  * '{_route_head(_ROUTE_WHOLE)}' — call read_file on it FIRST.",
     "    f\"  * 'short' — call read_file on it FIRST."),
    # LOBOTOMY.md spells out the same three phrases, so the model reads the route in the
    # schema instead of discovering it from a refusal. Changing one here must not silently
    # leave the schema describing something else.
    ('route: the schema is kept in step with the phrases',
     '    _ROUTE_WHOLE:   "reads whole — read_file first, then update_section",',
     '    _ROUTE_WHOLE:   "read it first",'),
    ('route: a page already read in full is not read again',
     '    if size and _ctx()._session_read_coverage.get(rel, 0) >= size:',
     '    if False:'),
    # The hover card's blurb comes from the index's own helper, so a page's index
    # entry and its card cannot say different things.
    ('preview: the blurb is the index blurb',
     '        "snippet":  first_desc_line(text),',
     '        "snippet":  "",',
     'tools/serve.py'),
    # A source page's lookup lists are sorted; Claims and Timeline are NOT — the
    # first is prose in bullet form, the second is chronological.
    ('sort: only Entities and Concepts are sorted',
     '        if not m or _norm_heading(m.group(1)) not in _LOOKUP_LIST_SECTIONS:',
     '        if not m:'),
    ('sort: heal_pages orders lists already on disk',
     '                _sorted = sort_lookup_lists(new)',
     '                _sorted = new'),
    # The once-per-section budget belongs to the PAGE, not the name. Key it by
    # title and every alias buys the same page another link in the same section.
    ('autolink: one mention per PAGE, not per name',
     '            _seen_key[0] = (_page_key, _sec_of[i])',
     '            _seen_key[0] = (title, _sec_of[i])'),
    # done()'s refusal is where the agent re-plans, so its routing must know what
    # the session already read — or it sends it to re-fetch a page it holds.
    ('done: the refusal routes each page through the shared answer',
     '                _rows = [f"  - {name} → wiki/{rel} [{_write_route(rel)[1]}]"',
     '                _rows = [f"  - {name} → wiki/{rel} [read_section it]"'),
    # A lookup taken before the source page exists is over a guessed list: one log
    # showed 7 names looked up against 10 committed. This hands back a lookup over
    # the committed list, in the message that creates it.
    ('create_file: a source page hands back its worklist lookup',
     '            _next = ("\\n\\nThe names this source page lists are your worklist — done() "',
     '            _next = ""'),
    # A fetch-failed article has exactly the shape the completeness guards look
    # for, and no move satisfies them — the deadlock cost two rounds.
    ('done: a fetch-failed raw file has nothing to ingest',
     '    if ctx._current_inbox_path and not _fetch_failed:',
     '    if ctx._current_inbox_path:'),
    ('done: the refusal describes what the session actually did',
     '                    "created no pages at all — no source page, no entity or concept pages")',
     '                    "created a source page but no entity or concept pages")'),
    # The 429 log line keeps the quotaId and drops the 1,200-char body. The quotaId is
    # the body's one unique contribution, so losing it makes the change a regression.
    ('429 log: the line still names the quota',
     '                        _brief, _quota_id(raw_body) or "quota unnamed", len(data) // 1024)',
     '                        _brief, "", len(data) // 1024)'),
    # All violations, not the first: a per-minute one listed ahead of a per-day one must
    # still take the coarse retry interval.
    ('429: every quotaId in the body is read, not just the first',
     '    for q in _QUOTA_ID_RE.findall(raw_body or ""):',
     '    for q in _QUOTA_ID_RE.findall(raw_body or "")[:1]:'),
    # A provider that returns the error object hands back the whole multi-line quota
    # blurb; uncapped, the "one short line" is the dump again.
    ('429 log: a long provider message is capped to one line',
     '            _brief = msg.strip().splitlines()[0][:160] if msg else "rate limited"',
     '            _brief = msg'),
    # One ingest per article. Two Wikify clicks used to queue two full agent turns over
    # the same raw file; at max_rpm: 1 that is a second ~40-minute run spending a per-day
    # quota on work the first run already did.
    ('wikify: a keyed job already in flight is not queued again',
     '            if key is not None and key in self._keys:\n                return self._keys[key], True',
     '            if False:\n                return self._keys[key], True',
     'tools/job_queue.py'),
    # The release matters more than the guard: leak a key and that article can never be
    # wikified again, which is worse than the duplicate.
    ('wikify: a finished job releases its key',
     '                        self._release_key(job_id)\n                    self._cleanup()',
     '                        pass\n                    self._cleanup()',
     'tools/job_queue.py'),
    # A drained job never runs, so the worker's release never fires for it.
    ('wikify: drain releases the keys it drops',
     '            # A drained job never runs, so the worker\'s release never fires for it.\n            self._release_key(job_id)',
     '            pass',
     'tools/job_queue.py'),
    ('wikify: the browser does not fire a second click through',
     '  if (window.wikifying.has(name)) return;\n  window.wikifying.add(name);',
     '  window.wikifying.add(name);',
     'tools/templates/inbox.html'),
    # The Wikified badge was 10px of text in 1px of padding — about 14px against the ~44px
    # a finger needs — and it was the only way to reach the page the article became.
    ('inbox ui: the page an article became has a full-size button',
     '          <a class="act-btn wikipage" href="/wiki/{{ item.wiki_path }}">View page →</a>',
     '          <span class="wikified-badge">done</span>',
     'tools/templates/inbox.html'),
    # Nothing disabled Wikify on an article already wikified: one click started another
    # ~40-minute ingest re-folding the same source into the same pages.
    ('inbox ui: Wikify is dead once the article is wikified',
     '          <button class="act-btn wikify" {% if item.wikified or item.ingest %}disabled',
     '          <button class="act-btn wikify" {% if item.ingest %}disabled',
     'tools/templates/inbox.html'),
    ('inbox ui: the poll-rendered row disables it too',
     '        <button class="act-btn wikify" ${item.wikified ? \'disabled',
     '        <button class="act-btn wikify" ${false ? \'disabled',
     'tools/templates/inbox.html'),
    # Blue was Read AND Wikify — the free one and the ~40-minute one, identical to look at.
    ('inbox ui: the expensive action is not the colour of the free one',
     '  .act-btn.wikify  { background: var(--warn); color: #fff; border: none; }',
     '  .act-btn.wikify  { background: var(--accent); color: #fff; border: none; }',
     'tools/templates/inbox.html'),
    # Search used to write style.display directly, so clearing the box revealed rows the
    # status filter had hidden. One writer, both predicates.
    ('inbox ui: the status filter composes with search',
     "            && (_statusFilter === 'all'",
     "            && (true",
     'tools/templates/inbox.html'),
    ('inbox ui: clearing the search box does not escape the filter',
     '    _searchMatches = null;\n    applyFilters();',
     "    document.querySelectorAll('.reading-item').forEach(el => el.style.display = '');",
     'tools/templates/inbox.html'),
    # The poll PREPENDS arrivals, which otherwise appear regardless of the filter.
    ('inbox ui: rows the poll adds obey the filter',
     '  applyFilters();\n  return true;\n}',
     '  ;\n  return true;\n}',
     'tools/templates/inbox.html'),
    # A scan is 30+ requests in 15s, each for a path matching no route. One line apiece
    # buries a running ingest, and this project has already had its disk filled by its own
    # log volume — but dropping them makes "am I being probed?" unanswerable.
    ('probe: an unmatched path is aggregated, not one line each',
     '        if resp.status_code == 404 and request.url_rule is None:',
     '        if False:',
     'tools/serve.py'),
    ('probe: a 404 from a REAL route keeps its own line',
     '        if resp.status_code == 404 and request.url_rule is None:',
     '        if resp.status_code == 404:',
     'tools/serve.py'),
    # NOTE: the first attempt here was `return None or (...)`, which is a NO-OP — None or
    # X is X — so it reported MISSED against correct code. A mutation that does not change
    # behaviour tests nothing and lies about coverage.
    ('probe: a scan is never silent',
     '            return (f"probe: {path} from {ip} matched no route \u2014 scanning for someone "\n'
     '                    f"else\'s backdoor. Further probes from this address are summarized.")',
     '            return None',
     'tools/serve.py'),
    # X-Forwarded-For is attacker-controlled; trusted only from our own proxy.
    ('probe: the forwarded address is read, so the log names the prober',
     '    fwd = request.headers.get("X-Forwarded-For", "")\n    return fwd.split(",")[-1].strip() or peer',
     '    return peer',
     'tools/serve.py'),
    ('probe: a public peer cannot forge its address',
     '    if not (addr.is_private or addr.is_loopback):\n        return peer',
     '    if False:\n        return peer',
     'tools/serve.py'),
    # The rightmost entry is what OUR proxy saw; anything left of it the client supplied.
    ('probe: only the hop our proxy observed is believed',
     '    return fwd.split(",")[-1].strip() or peer',
     '    return fwd.split(",")[0].strip() or peer',
     'tools/serve.py'),
    ('api key: the comparison is constant time',
     # Re-anchored when _api_auth grew the superset set: `any()` over a generator would
     # short-circuit and leak which key matched, so the guard is now the sum.
     '    if not sum(hmac.compare_digest(tok, _api_key(k)) for k in accepted):',
     '    if not any(tok == _api_key(k) for k in accepted):',
     'tools/serve.py'),
    # A tool line is written whether the call succeeded or was REFUSED. Ambiguous until
    # the path became a link; a link ASSERTS the page exists, so it became a false claim.
    ('refused call: the event carries its outcome',
     '                              "arg": arg_preview, "ok": ok,',
     '                              "arg": arg_preview, "ok": True,'),
    ('refused call: a refusal is marked in the live view',
     "        var mark = (ev.ok === false) ? '\\u2717 ' : '\\u2699 ';",
     "        var mark = '\\u2699 ';",
     'tools/templates/base.html'),
    ('refused call: a refusal is not linked',
     "      if (text.charAt(0) === '\\u2717') return _esc(text);",
     "      if (false) return _esc(text);",
     'tools/templates/base.html'),
    ('refused call: the saved log marks it too',
     '                        _mark = "" if _ok else "\\u2717 "',
     '                        _mark = ""',
     'tools/serve.py'),
    # The card was scoped to wiki.html and rejected any href with a #, so on the log links
    # — which carry .md AND a #section — it would have done nothing at all, twice over.
    ('hovercard: a link naming a section still gets a card',
     "    return p.startsWith('/wiki/') && p !== window.location.pathname;",
     "    return p.startsWith('/wiki/') && !String(a.getAttribute('href')).includes('#')\n           && p !== window.location.pathname;",
     'tools/templates/base.html'),
    # In-page links drop .md and the route adds it back; log links already carry it.
    ('hovercard: the preview url is not double-suffixed',
     "    if (!p.endsWith('.md')) p += '.md';     // in-page links drop it, log links keep it",
     "    p += '.md';",
     'tools/templates/base.html'),
    # A log lists one page many times, once per section.
    ('hovercard: both link shapes share one fetch',
     "    const href = pagePath(a.getAttribute('href'));\n    if (cache.has(href))",
     "    const href = a.getAttribute('href');\n    if (cache.has(href))",
     'tools/templates/base.html'),
    # The logs name the file every write touched and reading one meant copying the path
    # into the URL bar by hand.
    ('tool link: the page path becomes a link',
     "      var m = text.match(/(wiki\\/[A-Za-z0-9._\\/-]*\\.md)(\\s+\\u00a7\\s+(\\S.*?))?\\s*$/);",
     "      var m = null;",
     'tools/templates/base.html'),
    # The line already says which section was edited; that is where you want to land.
    ('tool link: a section edit links to the section',
     "      if (m[3]) href += '#' + _headingSlug(m[3]);",
     "      if (false) href += '#' + _headingSlug(m[3]);",
     'tools/templates/base.html'),
    ('tool link: the slug matches what the renderer emits',
     "      return String(s).replace(/[^\\w\\s-]/g, '').trim().toLowerCase().replace(/[-\\s]+/g, '-');",
     "      return String(s).toLowerCase();",
     'tools/templates/base.html'),
    # These strings are a path and a section name the MODEL chose.
    ('tool link: the display text is escaped',
     "      return _esc(before) + '<a class=\"tool-link\" href=\"' + _esc(href) + '\">'\n           + _esc(m[0].trim()) + '</a>';",
     "      return before + '<a class=\"tool-link\" href=\"' + href + '\">' + m[0].trim() + '</a>';",
     'tools/templates/base.html'),
    # Completed turns come from Jinja, not the event stream — the half that was missing
    # the sections in the first place.
    ('tool link: completed turns are linkified too',
     "    el.innerHTML = window.toolLineHtml(el.textContent);",
     "    ;",
     'tools/templates/chat.html'),
    # Three places built the tool-call label and serve.py's saved display log was the odd
    # one out: path only, no section. The live view was right; the record of it was not.
    ('tool label: a section tool names its section',
     '        out = f\'{args.get("path", "?")} § {args.get("section", "?")}\'',
     '        out = str(args.get("path", "?"))'),
    ('tool label: the saved chat history uses the shared builder',
     '                    arg = tool_arg_preview(fn, args)',
     '                    arg = args.get("path") or ""',
     'tools/serve.py'),
    ('tool label: the live stream uses the shared builder',
     '                arg_preview = tool_arg_preview(fn_name, args)',
     '                arg_preview = str(args.get("path", ""))[:80]'),
    # chat.html drew one array with two map expressions, one prefixing the gear; whichever
    # event came LAST decided how every earlier line looked.
    ('tool label: one formatter for both progress views',
     '    window.agentEventLine = function(ev) {',
     '    window.agentEventLine = function(ev) { return null; };\n    window._unused = function(ev) {',
     'tools/templates/base.html'),
    ('tool label: the retry text says which attempt',
     "          + (ev.max ? ' (attempt ' + ev.attempt + '/' + ev.max + ')' : '')",
     "          + ''",
     'tools/templates/base.html'),
    # /inbox/add had no duplicate check, and the filename is derived deterministically —
    # so a second add resolved to the same path and silently OVERWROTE it. Re-adding a URL
    # wiped pasted text and reset wikified:true; two different articles from one site
    # collapsed into one file, destroying the first.
    ('inbox/add: a URL already in the reading list is not re-captured',
     # Folded into _capture_article when the five doors became one, so the check the
     # web form used to own now lives there and all five transports share it.
     '    dup = _find_existing_capture(url=url) if url else None\n    if dup:',
     '    dup = _find_existing_capture(url=url) if url else None\n    if False:',
     'tools/serve.py'),
    ('inbox/add: a capture that already holds text is never rewritten',
     '            if expect_body is not None and body.strip() != expect_body.strip():',
     '            if False:',
     'tools/serve.py'),
    ('inbox/add: identical pasted text is not saved twice',
     '    _dup = _find_existing_capture(content=content)\n    if _dup:',
     '    _dup = _find_existing_capture(content=content)\n    if False:',
     'tools/serve.py'),
    # Two different articles whose first 60 characters are the same site chrome.
    ('inbox/add: a colliding slug gets its own filename',
     '    name = _unique_raw_name(name)\n    dest = RAW_DIR / name',
     '    dest = RAW_DIR / name',
     'tools/serve.py'),
    ('inbox/add: a colliding URL capture gets its own filename',
     '    dest = RAW_DIR / _unique_raw_name(filename or f"{slug}.md")',
     '    dest = RAW_DIR / (filename or f"{slug}.md")',
     'tools/serve.py'),
    # Over-normalizing merges two different articles, which loses the second as surely
    # as the overwrite did — so only known-meaningless parameters come off.
    ('inbox/add: only tracking parameters are ignored when comparing URLs',
     '            if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")]',
     '            if False]',
     'tools/serve.py'),
    ('inbox/add: host, scheme and trailing slash do not make a new story',
     '    path = p.path.rstrip("/")\n    return f"{host}{path}"',
     '    path = p.path\n    return f"{p.scheme}{host}{path}"',
     'tools/serve.py'),
    # A summary section grown by one dated news sentence per ingest. The size guard is the
    # mirror image — it catches a section that SHRINKS — and this failure is the one its
    # own comment already names, "the pile the wiki is not supposed to become".
    ('summary: a dated sentence bolted onto Overview is refused',
     '    _dated = _accreted_dated_sentences(section, old_text, new_text)\n    if _dated:',
     '    _dated = _accreted_dated_sentences(section, old_text, new_text)\n    if False:'),
    # Guard one write path and the model simply reaches the section by the other.
    ('summary: append_section is guarded too',
     '        if _dated:\n            log.warning("append_section: refused',
     '        if False:\n            log.warning("append_section: refused'),
    # Both conditions are needed: the old text surviving verbatim is the accretion
    # signature, and a genuine rewrite must pass.
    ('summary: only an edit that preserves the old text verbatim is accretion',
     '    if not old_norm or old_norm not in new_norm or len(new_norm) <= len(old_norm):',
     '    if not old_norm:'),
    # Only Overview/Definition. A dated sentence in Background is where it belongs.
    ('summary: only summary sections are policed',
     '    if _norm_heading(section) not in _SUMMARY_SECTIONS:\n        return []',
     '    if False:\n        return []'),
    # The page on disk is autolinked and the agent sends plain text, so a byte comparison
    # reports "changed" for a sentence nobody touched.
    ('summary: links are flattened before the versions are compared',
     '    return " ".join(_MD_LINK_RE.sub(r"\\1", text).split())',
     '    return text'),
    # "U.S. Senate" split in two, and the fragment then opened with a capital — so no
    # heuristic about the following text could repair it.
    ('summary: an initialism is not a sentence boundary',
     '_SENTENCE_SPLIT_RE = re.compile(r"(?<![A-Z]\\.)(?<=[.!?])\\s+(?=[\\"\'\\[(]?[A-Z])")',
     '_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\\s+(?=[\\"\'\\[(]?[A-Z])")'),
    # Principle 4: the refusal has to name the calls that work, not just the constraint.
    # The first live ingest resent the identical refused call twice. Four named moves were
    # not enough on their own, because nothing in the reply changed between attempts.
    ('summary: a repeated refusal escalates instead of repeating itself',
     '    if _n > 1:',
     '    if False:'),
    ('summary: the repeat count is per page and section',
     '        _key = f"{path}§{_norm_heading(section)}"',
     '        _key = "x"'),
    # Option 1 steered the agent into the date-in-heading rule: told to name a section it
    # chose '2026 Senate Campaign'. Principle 4's worst case, renaming one violation
    # into another.
    # It used to warn the model off a dated name; the rule it was warning about is gone,
    # so the escalated refusal now has to say a year IS allowed in an event's name — or it
    # steers the model to "Senate Campaign", which cannot hold two campaigns.
    ('summary: the refusal says a year is allowed in an event name',
     '            f"where <name> describes the SUBJECT. A year may be part of it when the "',
     '            f"where <name> is up to you. ("'),
    # Every example was a slow-burning event — outbreak, election, trial — so a single
    # day's remark read as not qualifying, and the most consequential claim in a source
    # ended up as 224 characters on a city page with no page of its own.
    ('summary: a single incident is a story in its own right too',
     '        f"remark, a raid, a resignation, a verdict, an order signed all qualify. If this "',
     '        f"outbreak, an election or a trial qualifies. If this "'),
    ('summary: the refusal gives the participant-vs-subject test',
     '        f"page is a PARTICIPANT in what happened rather than the subject of it, the event "',
     '        f"page is involved, the event "'),
    ('summary: the refusal names the moves',
     # Re-ranked after an ingest created eleven new sections from one article:
     # timeline first, append_section last.
     '        f"  1. It is one entry in an unfolding sequence → add_timeline_entry(path, date, "',
     '        f"  1. Put it somewhere else. ("'),
    # The bottom row of the history view is either the page's first version or the oldest
    # one that survived pruning, and calling both "origin unknown" lied about the first.
    ('history: an unpruned bottom row is the original, not merely the earliest kept',
     '    pruned = len(revs) >= _HISTORY_KEEP',
     '    pruned = True'),
    # Dated from THAT revision's own text, so a later edit cannot date the row.
    ('history: the original is dated from its own revision',
     '                       revs[0]["text"] if revs else current_text, re.MULTILINE)',
     '                       current_text, re.MULTILINE)'),
    # The first revision of a new page is its own autolink snapshot, so a create_file stamp
    # describes the creation. Any other tool says nothing about what came before it.
    ('history: only a create_file stamp is read back onto the original',
     '    _by_create = bool(born) and bool(revs) and revs[0]["tool"] == _TOOL_LABELS["create_file"]',
     '    _by_create = bool(born) and bool(revs)'),
    ('history: a page written once still shows its creation date',
     '        rows.append({"current": True, "id": None, "when": born, "why": "", "source": "",',
     '        rows.append({"current": True, "id": None, "when": "", "why": "", "source": "",'),
    ('history: the view tells the original from the earliest kept',
     '{%- elif r.original %}Original version{% if r.when %} — {{ r.when }}{% endif %}',
     '{%- elif r.original %}Earliest kept version',
     'tools/templates/wiki-history.html'),
    # A span of days is one of the shapes a hand-written timeline arrives in. Unrecognised,
    # it is filed as prose: kept above the list, out of order, and undeduplicated.
    ('timeline: a date span is recognised',
     '_TL_RANGE = r"(?:[ \\t]*(?:to|through|until|–|—|-)[ \\t]*(\\d{4}(?:-\\d{2}){0,2})(?![-\\d]))?"',
     '_TL_RANGE = r"()?"'),
    # Sorting, the future check and the duplicate check all key on the START, or a span
    # sorts and validates by its tail.
    ('timeline: a span sorts by its start',
     '    parts = _tl_start(date).split("-")',
     '    parts = date.split("-")'),
    ('timeline: to/through/until/- all store one shape',
     '    return f"{start} to {end}" if end and end != start else start',
     '    return start'),
    ('timeline: the END of a span is checked against today too',
     '    for _d in {_tl_start(date), date.split(" to ")[-1]}:',
     '    for _d in {_tl_start(date)}:'),
    ('timeline: a span is accepted by the tool',
     '    if not (_TL_DATE_RE.match(date) or _TL_SPAN_RE.match(date)):',
     '    if not _TL_DATE_RE.match(date):'),
    # Queue persistence. The queue was in-memory only, so a deploy silently emptied a
    # ~20-hour batch and the reading list then correctly showed every article as idle.
    ('queue: a submitted job is recorded for a restart',
     '        if key:\n'
     '            with self._lock:\n'
     '                self._pending_keys.append(key)\n'
     '            self._save_pending()',
     '        if False:\n'
     '            with self._lock:\n'
     '                self._pending_keys.append(key)\n'
     '            self._save_pending()',
     'tools/job_queue.py'),
    ('queue: the RUNNING job is not re-queued on restart',
     # Re-queueing it makes an article that crashes the server into a crash loop that
     # survives restarts.
     '                    _k = self._job_keys.get(job_id)\n'
     '                    if _k in self._pending_keys:\n'
     '                        self._pending_keys.remove(_k)',
     '                    pass',
     'tools/job_queue.py'),
    ('queue: draining clears the restart mirror',
     '        if dropped:\n            self._save_pending()',
     '        if dropped:\n            pass',
     'tools/job_queue.py'),
    ('queue: the mirror is cleared before any resume attempt',
     # Left in place, a job that cannot be built is retried on every restart forever.
     '        self._pending_keys = []\n        self._save_pending()\n        resumed = 0',
     '        resumed = 0',
     'tools/job_queue.py'),
    ('queue: a resume builder that declines drops the job',
     '            if not built:\n'
     '                log.info("resume: %s is no longer queueable — dropping", key)\n'
     '                continue',
     '            if not built:\n'
     '                built = (None, None, [], "", None, None)',
     'tools/job_queue.py'),
    ('queue: resume skips an article already wikified or archived',
     '        if fm.get("wikified") or fm.get("archived"):\n            return None',
     '        if False:\n            return None',
     'tools/serve.py'),
    ('queue: listing does not consume the queue',
     '            waiting = [(j[0], None) for j in list(self._q.queue)]',
     '            waiting = [(self._q.get_nowait()[0], None) for _ in range(self._q.qsize())]',
     'tools/job_queue.py'),
    ('queue: dropping one releases its key',
     '        self._release_key(job_id)\n        self._save_pending()\n'
     '        log.info("Dropped queued job %s from the queue", job_id)',
     '        self._save_pending()\n'
     '        log.info("Dropped queued job %s from the queue", job_id)',
     'tools/job_queue.py'),
    ('queue: drop leaves the running job alone',
     '            keep = [j for j in self._q.queue if j[0] != job_id]',
     '            keep = list(self._q.queue)',
     'tools/job_queue.py'),
    # In-flight state. The browser used to guess it; three ways that was wrong, and the
    # one that matters is the direction nothing was watching — a drain freeing a row.
    ('in-flight: the running article is distinguished from the waiting ones',
     '        return {k: ("running" if k == running_key else "queued") for k in keys}',
     '        return {k: "queued" for k in keys}',
     'tools/job_queue.py'),
    ('in-flight: the listing reports the queue\'s answer per item',
     '        "ingest":      in_flight.get(f"ingest:{f.name}", ""),',
     '        "ingest":      "",',
     'tools/serve.py'),
    ('in-flight: a queue failure costs the column, not the page',
     '    try:\n        _in_flight = job_queue.in_flight()\n    except Exception:\n        _in_flight = {}',
     '    _in_flight = job_queue.in_flight()',
     'tools/serve.py'),
    ('in-flight: the poll frees a row the queue has let go',
     "      else                             { btn.disabled = false; btn.textContent = 'Wikify'; }",
     '      else                             { }',
     'tools/templates/inbox.html'),
    ('in-flight: the local set follows the server both ways',
     '      else window.wikifying.delete(item.name);',
     '      else ;',
     'tools/templates/inbox.html'),
    # Wikify All. The button never touched the queue, and the route lied about what it
    # had queued; both halves need a mutation or the fix can silently revert.
    ('wikify-all: the button posts to the queue route',
     "    const r = await apiFetch('/inbox/process-all', {method: 'POST'});",
     "    const r = {queued: 0};",
     'tools/templates/inbox.html'),
    ('wikify-all: queued rows cannot be started again',
     '        if (b) { b.disabled = true; b.textContent = \'Queued\'; }',
     '        if (b) { }',
     'tools/templates/inbox.html'),
    ('process-all: the whole batch is queued, not chained',
     '        queued.append(filename)\n'
     '        log.info("inbox/process-all: queued %s as job %s", filename, job_id)',
     '        queued.append(filename)\n'
     '        log.info("inbox/process-all: queued %s as job %s", filename, job_id)\n'
     '        break',
     'tools/serve.py'),
    ('process-all: reports what it actually queued',
     '    return {"queued": len(queued), "already_running": len(already),',
     '    return {"queued": len(unprocessed), "already_running": len(already),',
     'tools/serve.py'),
    ('process-all: a duplicate does not stop the loop',
     '            already.append(filename)\n            continue',
     '            already.append(filename)\n            return {"queued": len(queued)}',
     'tools/serve.py'),
    ('wikify: the browser releases on every exit path',
     '    window.wikifying.delete(name);',
     '    ;',
     'tools/templates/inbox.html'),

    # merge --carry. The feature is a convenience; the guards around it are not, because
    # the thing it would be easiest to get wrong is appending to a summary, which is the
    # wiki's worst existing defect.
    ('merge-carry: a summary is never appended to',
     '        c["summary"] = _norm_heading(c["section"]) in _SUMMARY_SECTIONS',
     '        c["summary"] = False'),
    ('merge-carry: the carried text reaches disk even when the merge then refuses',
     # The bug a whole green suite walked past: a summary delta returns before the
     # survivor write at the bottom, so a carry was reported and dropped.
     '                s_text = carried\n'
     '                if not dry_run:\n'
     '                    _atomic_write(surv, s_text)\n'
     '                    s_on_disk = s_text',
     '                s_text = carried'),
    ('merge-carry: a carry with no other change is still written',
     '    if not dry_run and new_s != s_on_disk:',
     '    if not dry_run and new_s != s_text:'),
    ('merge: a loser paragraph that EXTENDS the survivor is not already-said',
     # Pre-existing data loss. The old line-level test asked whether either line contained
     # the other, so a paragraph repeating the survivor's and adding a sentence counted as
     # redundant and was deleted with the page. Silently, with no --force.
     '        fresh = [sent.strip() for sent in _sentences(c["raw"])\n'
     '                 if len(_fold(sent)) > 25\n'
     '                 and not any(_fold(sent) in sc for sc in s_claims)]',
     '        fresh = []'),
    # The summary carry is only defensible because it is MARKED. Each half of the marker
    # gets a mutation: one a grep can see, one a reader can.
    ('merge-carry: a carried summary is marked in the body',
     '                    groups.setdefault(dest, []).append(_carry_todo_line(loser_rel))',
     '                    pass'),
    ('merge-carry: a carried summary flags the page in frontmatter',
     '            result["todo"] = _CARRY_TODO_FM',
     '            result["todo"] = None'),
    ('merge-carry: a clean merge is not flagged todo',
     '        if summary_carried:\n            result["todo"] = _CARRY_TODO_FM',
     '        if True:\n            result["todo"] = _CARRY_TODO_FM'),
    ('merge-carry: --strict-summary still refuses',
     '                if strict_summary:\n                    continue',
     '                if False:\n                    continue'),
    ('merge-carry: a summary lands in the SURVIVOR\'s section, not the loser\'s',
     '                dest = _survivor_summary(s_text)[0]',
     '                pass'),
    # The utility-tag namespace. Its whole value is that the model is never offered one.
    ('tags: a utility tag is kept out of the vocabulary offered to the model',
     '    tags = [t for t in _collect_tags() if not is_utility_tag(t)]',
     '    tags = _collect_tags()'),
    ('tags: is_utility_tag normalizes before deciding',
     '    return norm_tag(tag).startswith(_UTILITY_TAG_PREFIX)',
     '    return tag.startswith(_UTILITY_TAG_PREFIX)'),
    ('merge-carry: a carried summary tags the page _todo',
     '                result["todo_tag"] = _TODO_TAG',
     '                pass'),
    ("merge-carry: the page's existing tags are kept when _todo is added",
     '            if _TODO_TAG not in _tags:\n                _tags.append(_TODO_TAG)',
     '            if _TODO_TAG not in _tags:\n                _tags = [_TODO_TAG]'),

    # Search. The prefilter is only safe because of its gate, and only useful if it is
    # actually reached.
    ('search: the keyword prefilter runs before the substitutions',
     '        if _prefilter_ok and lit_groups:\n'
     '            if not all(any(lit in low for lit in g) for g in lit_groups):\n'
     '                continue',
     '        if False and lit_groups:\n'
     '            if not all(any(lit in low for lit in g) for g in lit_groups):\n'
     '                continue'),
    ('search: a bracket keyword falls off the fast path',
     '    _prefilter_ok = all(c not in t for g in lit_groups for t in g for c in "]()")',
     '    _prefilter_ok = True'),
    ('search: the substitutions still reject a link-URL-only match',
     "            searchable = _LINK_URL_RE.sub(']()', searchable)\n"
     '            if lit_groups and not all(any(lit in searchable for lit in g)\n'
     '                                      for g in lit_groups):\n'
     '                continue',
     "            searchable = _LINK_URL_RE.sub(']()', searchable)\n"
     '            if False:\n'
     '                continue'),
    ('merge-carry: a created section is reported, not slipped in',
     '        made.append(section)',
     '        pass'),
    # All four reported from one live run merging two concept pages into an entity page.
    ("merge-carry: the refusal names the SURVIVOR's summary, not the loser's",
     '            sec, verb = _survivor_summary(s_text)',
     "            sec, verb = (detail[0]['section'] or 'Overview'), 'update_section'"),
    ('merge-carry: a survivor lacking a summary is told to append one',
     '            return found[0].lstrip("# ").strip(), "update_section"',
     '            return found[0].lstrip("# ").strip(), "append_section"'),
    ('merge-carry: a carried list stays one list',
     '        block = _carry_block(lines)',
     '        block = "\\n\\n".join(lines)'),
    ("merge-carry: a line with nothing dropped is carried verbatim, indent and all",
     '            c["new"] = c["raw"]',
     '            c["new"] = " ".join(fresh)'),
    ("merge: a bullet's list marker is stripped before comparing sentences",
     '        n = _MD_LINK_RE.sub(r"\\1", text).strip().lstrip("-*\\u2022 ").strip()',
     '        n = _MD_LINK_RE.sub(r"\\1", text)'),

    # page_report. A report's value is entirely in not crying wolf, so most of these
    # protect a filter rather than a finding.
    ('page-report: an empty section needs every heading word in the source slug',
     "            backing = [sl for sl in source_slugs\n"
     "                       if all(w in sl.lower() for w in words)]",
     "            backing = [sl for sl in source_slugs\n"
     "                       if any(w in sl.lower() for w in words)]",
     'tools/page_report.py'),
    ('page-report: a one-word heading is never matched against a slug',
     '        if len(words) >= 2:',
     '        if words:',
     'tools/page_report.py'),
    ('page-report: two headings colliding after date absorption are reported',
     '    return [{"merged": v[0][1], "from": [n for n, _ in v]}\n'
     '            for v in groups.values() if len({n for n, _ in v}) > 1]',
     '    return []',
     'tools/page_report.py'),
    ('page-report: a pile needs size AND dated news, not either',
     '        if s["chars"] >= total * share and len(dated) >= min_dated:',
     '        if s["chars"] >= total * share or len(dated) >= min_dated:',
     'tools/page_report.py'),
    ('page-report: duplication is compared with links flattened',
     '    flat = _norm_prose(text).lower()',
     '    flat = text.lower()',
     'tools/page_report.py'),
    ('page-report: containment, so a bullet inside a paragraph is found',
     '            score = len(shared) / min(len(a["sh"]), len(b["sh"]))',
     '            score = len(shared) / max(len(a["sh"]), len(b["sh"]))',
     'tools/page_report.py'),
    ("page-report: a bullet's bold label does not hide the duplicate",
     '                out.append({"section": s["name"], "text": it,\n'
     '                            "cmp": _BULLET_LABEL_RE.sub("", it)})',
     '                out.append({"section": s["name"], "text": it, "cmp": it})',
     'tools/page_report.py'),
    ('page-report: a short repeated phrase is not a finding',
     '        if len(norm) < min_chars:',
     '        if False:',
     'tools/page_report.py'),
    ('page-report: a split name must be a page the autolinker knows',
     '            if not hit:\n                continue',
     '            if False:\n                continue',
     'tools/page_report.py'),
    ('page-report: an honorific before a name is not a split',
     "                if not re.fullmatch(r\"[A-Z][\\w.'\u2019-]*\", w) or w.lower() in _HONORIFICS:",
     "                if not re.fullmatch(r\"[A-Z][\\w.'\u2019-]*\", w):",
     'tools/page_report.py'),
    ('page-report: a sentence-ending period does not join two words into a name',
     '                if w.endswith(".") and not (\n'
     '                        agent._ABBREV_TAIL_RE.search(w)\n'
     '                        or re.fullmatch(r"(?:[A-Z]\\.)+", w)):\n'
     '                    break',
     '                if False:\n                    break',
     'tools/page_report.py'),
    ('page-report: the generated Sources section is not scanned for body links',
     '        if s["generated"]:\n            continue\n'
     '        for line in s["body"].split("\\n"):',
     '        if False:\n            continue\n'
     '        for line in s["body"].split("\\n"):',
     'tools/page_report.py'),
    ('page-report: competing targets are grouped on subject words',
     '        if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):\n'
     '            w = w[:-1]',
     '        if False:\n            w = w[:-1]',
     'tools/page_report.py'),
    ('page-report: the noisier subset tier stays opt-in',
     '    if include_subsets:',
     '    if True:',
     'tools/page_report.py'),
    ('page-report: duplicate sources are found by title, since slugs cannot collide',
     '                titles[" ".join(t.lower().split())].append((stem, t))',
     '                titles[stem].append((stem, t))',
     'tools/page_report.py'),
    # Two /save requests one second apart created `…md` and `…-2.md` for one article:
    # check-and-write was not atomic, so both looked at the directory before either wrote.
    ('capture: check-and-write is atomic, so a racing pair cannot both save',
     '    with _capture_lock:',
     '    if True:',
     'tools/serve.py'),
    # The beacon waited 38s behind a 44s autolink, the bookmarklet's deadline fired, and
    # the fallback navigated the article tab away. A beacon's reply is a 1x1 GIF, so
    # there was never a message in it to wait for.
    ('save: a beacon is answered before the capture, not after it',
     '        threading.Thread(target=_bg, daemon=True, name=_BEACON_THREAD).start()',
     '        _bg()',
     'tools/serve.py'),
    # A tool call whose path swallowed the next JSON field was refused identically every
    # round, with nothing to terminate it, at 1800s a round on a spent daily quota.
    ('parse_args: a path that swallowed the next argument is repaired',
     '        args["path"] = _repair_path_spill(args["path"])',
     '        pass',
     'tools/agent.py'),
    # The repair must never admit a slug the validator would have refused: a bad
    # filename is permanent and appears in every link to the page.
    ('path_spill: the truncated path still has to be a valid slug',
     '    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", stem):\n        return path',
     '    if False:\n        return path',
     'tools/agent.py'),
    # Principle 4: the refusal described the convention and never said what to type.
    ('create_file: the bad-slug refusal names the corrected path',
     '            f"Resend the SAME call with path=\\"{_suggest}\\" if that names the page "',
     '            f"Resend with a corrected path. "',
     'tools/agent.py'),
    # "AI busy — retrying in 1800s" reads as a hiccup and means ~30 hours.
    ('retry: a spent daily quota is not reported as a busy server',
     '    if isinstance(exc, _LLMError) and exc.long_backoff:\n        evt["msg"] = (',
     '    if False:\n        evt["msg"] = (',
     'tools/agent.py'),
    # A paste of nothing but links became ONE junk item: is_url required no newline.
    ('inbox_add: a paste of nothing but links is a batch',
     '    batch = None if name else _split_url_batch(content)',
     '    batch = None',
     'tools/serve.py'),
    # The safety half. An article that merely CONTAINS a URL line must never be split —
    # destroying a paste is what this route has already been repaired for three times.
    ('url_batch: every line must be a URL, or it is one note',
     '    if len(urls) < 2 or not all(_BARE_URL_LINE.match(l) for l in urls):',
     '    if len(urls) < 2:',
     'tools/serve.py'),
    ('url_batch: one URL is not a batch',
     '    if len(urls) < 2 or not all(_BARE_URL_LINE.match(l) for l in urls):',
     '    if not all(_BARE_URL_LINE.match(l) for l in urls):',
     'tools/serve.py'),
    # _fetch_and_patch spawns a thread per capture, so an unbounded paste fans out one
    # concurrent fetch per URL at one site.
    ('url_batch: the batch is capped',
     '    over = urls[_MAX_URL_BATCH:]\n    urls = urls[:_MAX_URL_BATCH]',
     '    over = []',
     'tools/serve.py'),
    # Twenty links and one failure must save nineteen, not none.
    ('url_batch: one bad link does not lose the rest',
     '        except Exception as e:                      # one bad URL must not lose the rest',
     '        except NotImplementedError as e:',
     'tools/serve.py'),
    ('inbox: a batch names the links that did not land',
     "  if (data.failed.length) {\n    msg += '\\n\\nNot saved:\\n' + data.failed",
     "  if (false) {\n    msg += '\\n\\nNot saved:\\n' + data.failed",
     'tools/templates/inbox.html'),
    ('inbox: a batch counts duplicates and failures, not just what saved',
     "  if (data.duplicates.length) bits.push(`${data.duplicates.length} already here`);",
     "  if (false) bits.push(`${data.duplicates.length} already here`);",
     'tools/templates/inbox.html'),
    # One /reading-list load read 8.2 MB — 100% of the reading list — to draw a title
    # and a 200-character excerpt per row. 18 seconds on the jail, while the server was
    # idle in the ingest's pacing sleep.
    ('inbox_listing: a row is drawn from a bounded prefix, not the whole article',
     '            head = fh.read(_FM_PREFIX_BYTES)\n            complete = fh.read(1) == ""',
     '            head = fh.read()\n            complete = True',
     'tools/serve.py'),
    # The cheap path may be slow; it may not be WRONG. has_content False for an article
    # that has content hides its Read button and makes a saved story look empty.
    ('inbox_listing: a body starting past the prefix falls back to a full read',
     '    if unterminated_fm or no_body_yet:',
     '    if False:',
     'tools/serve.py'),
    ('inbox_listing: frontmatter running past the prefix falls back too',
     '    unterminated_fm = head.lstrip().startswith("---") and not fm',
     '    unterminated_fm = False',
     'tools/serve.py'),
    # A page view arrived 16s into a 39s autolink and finished one second after it
    # ended: 2496ms at the stock 5ms switch interval, 157ms at 0.2ms, with the autolink
    # itself no slower.
    ('gil: the switch interval is shortened at startup',
     '    sys.setswitchinterval(iv)',
     '    pass',
     'tools/serve.py'),
    ('gil: a nonsensical interval is refused rather than applied',
     '    if not (0.00001 <= iv <= 0.05):',
     '    if False:',
     'tools/serve.py'),
    ('gil: startup actually calls the tuner',
     '    _tune_gil()\n    _warn_low_disk()',
     '    _warn_low_disk()',
     'tools/serve.py'),
    # The post-ingest chain walked the whole wiki after every article: 2.6s heal + 7.3s
    # validate at 13,000 pages, for an ingest that touched ~20.
    ('post_ingest: heal is scoped to the pages the ingest touched',
     '        healed = heal_pages(only=_touched or None)',
     '        healed = heal_pages()',
     'tools/serve.py'),
    ('heal_pages: a scoped heal does not walk the whole wiki',
     '        targets = [(Path(f), True) for f in only\n                   if Path(f).is_file() and Path(f).name != "index.md"]',
     '        targets = []',
     'tools/agent.py'),
    ('validate_ingest: scoped to the ingest, not the wiki',
     '    all_pages = [Path(p) for p in only] if only else list(wiki_pages())',
     '    all_pages = list(wiki_pages())',
     'tools/agent.py'),
    # An empty session must mean "sweep", never "check nothing".
    ('session_touched: a page that is gone is not reported as touched',
     '        if k not in seen and p.is_file():',
     '        if k not in seen:',
     'tools/agent.py'),
    # A successful GET was never logged at any duration, so an 18-second page view left
    # no trace in the one log this project reads.
    ('request_log: a slow GET is logged',
     '            if (_slow or request.method != "GET" or resp.status_code >= 400) \\',
     '            if (request.method != "GET" or resp.status_code >= 400) \\',
     'tools/serve.py'),
    # Per page VIEW, at 13,000 pages: a full directory walk to compute a boolean.
    ('wiki_sections: the tab check stops at the first page',
     '            if next((f for f in dpath.glob("*.md") if f.name != "index.md"), None):',
     '            if [f for f in dpath.glob("*.md") if f.name != "index.md"]:',
     'tools/serve.py'),
    # "When I add an article, it doesn't show up in the list for a while." The browser
    # asked /inbox/list to learn what it had just saved — a second round trip to describe
    # the one file the save already had in its hand.
    ('inbox_add: the save returns the row it just created',
     '                "item": _new_inbox_item(res["path"])}',
     '                }',
     'tools/serve.py'),
    ('inbox_add: a pasted note comes back with its row too',
     '    return {"ok": True, "filename": dest.name, "item": _new_inbox_item(dest)}',
     '    return {"ok": True, "filename": dest.name}',
     'tools/serve.py'),
    # A rendering error must not cost the save: the article is on disk either way.
    ('new_inbox_item: a row that cannot be built does not fail the save',
     '    except Exception:\n        log.exception("could not build the row for %s", path)\n        return None',
     '    except Exception:\n        raise',
     'tools/serve.py'),
    ('inbox: saving draws the row from its own reply',
     '    if (!data.item || !insertItems([data.item])) pollSoon();',
     '    pollSoon();',
     'tools/templates/inbox.html'),
    ('inbox: the save button says it is saving',
     "  if (btn) { btn.disabled = true; btn.textContent = 'Saving…'; }",
     '  if (btn) { }',
     'tools/templates/inbox.html'),
    # Returning from the share sheet restores from the bfcache: the page is resumed, not
    # loaded, so visibilitychange alone leaves the list as stale as when you left it.
    ('inbox: a bfcache restore re-polls',
     "  window.addEventListener('pageshow', (e) => { if (e.persisted) schedule(0); });",
     '  ;',
     'tools/templates/inbox.html'),
    ('inbox: regaining focus re-polls',
     "  window.addEventListener('focus', () => schedule(0));",
     '  ;',
     'tools/templates/inbox.html'),
    # Six copies of the launcher globbed a directory layout the browser images do not
    # use, so every browser test skipped with "chromium unavailable" while a working
    # chromium sat right there — 65 tests silently uncovered.
    ('harness: the chromium launcher finds a browser whatever its layout',
     '            found += [str(p) for p in root.glob(pat) if p.is_file() and os.access(p, os.X_OK)]',
     '            pass',
     'tests/harness.py'),
    # The reading list's header at 390px: one flex row that could neither wrap nor
    # shrink, so it overlapped itself — the count under the filter, Wikify All on top of
    # + Save. Reported with a screenshot.
    ('inbox: the topbar wraps rather than overlapping itself',
     '    display: flex; align-items: center; flex-wrap: wrap; gap: 8px;',
     '    display: flex; align-items: center; gap: 8px;',
     'tools/templates/inbox.html'),
    # Without the ⋯ button, Archived and Wikify All are simply unreachable on a phone:
    # the panel they live in is only displayed when the menu is open.
    ('inbox: the overflow button appears on a narrow screen',
     '      display: flex; align-items: center; justify-content: center;\n      min-width: 40px; height: 32px; padding: 0 10px; cursor: pointer;',
     '      display: none;\n      min-width: 40px; height: 32px; padding: 0 10px; cursor: pointer;',
     'tools/templates/inbox.html'),
    # An anonymous capture thread cannot be waited for, so a test lets it outlive its
    # temp wiki and the write lands in the repo's real raw/ — after the harness's exit
    # check. Five test stories reached the working tree that way, suite green.
    ('save: the beacon capture thread is named, so it can be waited for',
     '        threading.Thread(target=_bg, daemon=True, name=_BEACON_THREAD).start()',
     '        threading.Thread(target=_bg, daemon=True).start()',
     'tools/serve.py'),
    # The timeout branch called f(), whose window.open is blocked inside a setTimeout
    # (no user gesture), so it fell through to location.href. A slow server is not a
    # blocked beacon.
    ('bookmarklet: a timeout reports, it does not fall back',
     "    +   \"t('Still saving to Lobotomy\\\\u2026')},20000);\"",
     "    +   'f()},6000);'",
     'tools/templates/bookmarklet_macro.html'),
]

PRELUDE = ('WIKI_DIR  = REPO_ROOT / "wiki"',
           'WIKI_DIR  = REPO_ROOT / "wiki"\n_WIKI_DIR_AT_IMPORT = WIKI_DIR')


def main() -> int:
    pattern = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    original = AGENT.read_text(encoding="utf-8")
    seeded = original.replace(*PRELUDE)          # only used by the wiki_pages mutation
    # Every file any mutation touches, so the finally block restores all of them. Read
    # once, before anything is written, and never re-read: restoring from a file this
    # script has already mutated would make the damage permanent.
    originals = {AGENT: original}

    caught = missed = stale = 0
    try:
        for name, find, replace, *rest in MUTATIONS:
            if pattern and pattern not in name.lower():
                continue
            target = REPO / rest[0] if rest else AGENT
            if target not in originals:
                originals[target] = target.read_text(encoding="utf-8")
            base = originals[target]
            if target == AGENT and "_WIKI_DIR_AT_IMPORT" in replace:
                base = seeded
            if base.count(find) != 1:
                print(f"  STALE   {name}  (anchor matched {base.count(find)}x — "
                      f"the code moved; fix this mutation)")
                stale += 1
                continue
            # Restore every file touched so far BEFORE applying this one. Without this,
            # mutations in different files stack: the run that added multi-file support
            # left agent.py mutated while mutating rename_page.py, and reported CAUGHT for
            # a guard whose removal no test actually noticed — the failures came from the
            # previous mutation. A mutation runner that lies about coverage is worse than
            # not having one.
            for _t, _text in originals.items():
                _t.write_text(_text, encoding="utf-8")
            target.write_text(base.replace(find, replace), encoding="utf-8")
            # --failfast: the verdict below is the exit code and nothing else, so ONE red
            # test is the whole answer and running the other five hundred buys nothing.
            # Not a loosening — a CAUGHT mutation is exactly as caught, it is just found
            # sooner. A MISSED one still pays for the full suite, because proving that
            # nothing objected means running everything.
            r = subprocess.run([sys.executable, str(RUNNER), "--failfast"],
                               capture_output=True, text=True, cwd=REPO)
            summary = next((l.strip() for l in reversed(r.stdout.splitlines())
                            if "failure(s)" in l), "")
            if r.returncode != 0:
                caught += 1
                print(f"  CAUGHT  {name}\n            {summary}")
            else:
                missed += 1
                print(f"  MISSED  {name}  ** no test objected **")
    finally:
        for target, text in originals.items():
            target.write_text(text, encoding="utf-8")
            assert target.read_text(encoding="utf-8") == text, \
                f"{target.name} was not restored!"

    print(f"\n{caught} caught, {missed} missed, {stale} stale.")
    if missed or stale:
        print("A MISSED guard can be deleted without any test objecting. Write the test.")

    # A pattern that matches NOTHING used to print "0 caught, 0 missed, 0 stale" and exit
    # 0 — identical to a clean run, so a run that verified no guard at all read as a pass.
    # Observed: `mutate.py "section-handback|page-report"` selected zero mutations, because
    # the pattern is a substring test and not a regex, and the result was very nearly
    # accepted as six CAUGHT.
    #
    # Same shape as the chromium launcher in CLAUDE.md, where breaking it made 65 tests
    # SKIP and no runner counted that as a failure: the defect and its own symptom are
    # indistinguishable, so the only fix is to make the empty case loud.
    if pattern and not (caught or missed or stale):
        print(f"\nNo mutation name contains {pattern!r} — nothing was tested, and this is "
              f"NOT a pass.\nThe argument is a plain substring, not a regex and not a "
              f"list: run one pattern at a time.")
        return 2
    return 1 if (missed or stale) else 0


if __name__ == "__main__":
    sys.exit(main())
