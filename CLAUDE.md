# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

Lobotomy is a personal knowledge-base server where LLMs synthesize knowledge at ingest time and write it permanently into a wiki — not retrieved at query time. Three layers: immutable raw sources (`raw/`), LLM-generated wiki pages (`wiki/`), and an operating schema (`LOBOTOMY.md`).

## Running the Server

```sh
pip install -r requirements.txt      # flask, markdown — nothing else; API calls use stdlib urllib
cp config.json.example config.json   # then fill in the active provider's api_key, admin creds
python3 tools/serve.py               # web UI at http://127.0.0.1:8080
```

Alternative CLI (no Flask needed):
```sh
python3 tools/wiki.py                      # interactive REPL
python3 tools/wiki.py "ingest raw/file.md" # one-shot command
```

**`tools/README.md` documents every tool in `tools/` with sample command lines — read it
before adding another one.** The maintenance CLIs need no LLM and no API cost: `search.py`,
`relink.py` (the catch-up sweep that adds links to pages written before their subjects
existed), `rename_page.py`, `unlink_headings.py`, `repair_links.py`,
`repair_frontmatter.py`, `rebuild_sources.py`, `section_inventory.py`,
`promote_openers.py`, `rename_section.py`, `merge_page.py`, `find_duplicate_pages.py`, `find_duplicate_sections.py`,
`overview_drift.py` (which summary sections have turned into piles of dated headlines),
`undo_pass.py` (put back everything one named pass wrote, skipping pages something
wrote after it), `add_story.py` (put an article into the reading list without the browser,
for when the paste box will not take it), `prune_history.py` (what the history store costs,
and how to reclaim it), and `lint.sh`.

All of them go through `agent._atomic_write`, so their edits are recorded in page history
and keep the tree's ownership — an existing file keeps its own owner and mode, a new file
takes its parent's, and new directories go through `_mkdir_inheriting`. That is what makes
them safe to run as root beside a server running as another user, with no `su` ceremony;
**anything new that writes to the wiki must do the same.** `repair_links.py` did not for a
long time, and its repairs were neither revertable nor safe to run as root. Never call
`mkdir(parents=True)` directly under `wiki/`: a level created by root is root-owned inside
a tree the server has to keep writing, and it fails silently in the history path, which
deliberately never raises.

## Architecture

### Core modules

**`tools/agent.py`** — the heart of the system. All AI tool implementations (`_read_file`,
`_read_section`, `_update_file`, `_update_section`, `_append_section`, `_replace_text`,
`_add_timeline_entry`, `_create_file`, `_lookup_titles`, `_search_wiki`, `_search_raw`,
`_autolink`, `_fetch_url`, `_done`, `_rebuild_index`), the agentic loop
(`stream_agent_turn`, `run_agent_turn`), the LLM provider abstraction, page version
history, and the whole-wiki maintenance passes (`heal_pages`, `relink_all`,
`unlink_headings`). Both `serve.py` and `wiki.py` are thin layers over it.

Tools are registered in two places that must stay in sync: `TOOL_FNS` (name → callable)
and `TOOL_DEFS` (the JSON schema sent to the model). `system_prompt()` appends a
quick-reference table that also needs the new row.

**`tools/serve.py`** — Flask web server. Routes for: `/chat` (streaming AI), `/wiki/*` (rendered markdown), `/inbox` (read-it-later), auth, and settings. Imports `agent.py` for AI functionality and `job_queue.py` for background jobs.

`list_inbox()` is the one hot path in it, because **`/inbox` polls `/inbox/list` every 8
seconds while the tab is visible** and both go through it. So a per-item cost there is not
paid once on a page load, it is paid continuously against the same server that renders the
wiki and runs ingests. It was resolving "which `wiki/sources` page came from this raw file"
inside the per-item loop, globbing and frontmatter-parsing source pages until it hit the
match — and a miss parsed all of them. That map is identical for every item, so 90 reading-
list items rebuilt the same dictionary ~85 times: 1.03s → 0.03s once it was built once
(90 items, 1,500 source pages). Deliberately **not** cached across requests — the polling
exists to notice items that have just been wikified, so a cache would break the feature it
serves. `tests/test_inbox_listing.py` counts reads rather than timing them, because the
complexity is what regressed and wall-clock is flaky on someone else's disk.

**And once per REQUEST was still the wrong unit, which is what made sharing an article time
out** (`_raw_source_index`, `_sources_dir_key`). Reported as *"i can't add articles to the
reading list (using share in iOS) they timeout, because the server is busy processing
ingestions? not sure about cause, but timing problems somewhere"* — the instinct was right
and the mechanism is measurable.

Measured on a 1,500-source-page tree: one `/inbox/list` cost **1,590 file reads**, 1,500 of
them rebuilding that map. One call is 93ms and harmless. **Six at once took 3.5 seconds
each** — worse than serialising them would be:

    sequential /inbox/list x4:   93, 92, 92, 93 ms
    6 concurrent /inbox/list:    3507, 3474, 3443, 3496, 3455, 3482 ms   (wall 3.5s)

**The GIL is not the mechanism in the way the earlier entry ruled out, and it is not
innocent either.** A monitor thread ticking through a 48-second autolink saw a longest
stall of **37ms** and a median of **5.365ms** — exactly the interpreter's switch interval,
with zero stalls over 100ms. So no single call hogs it, and that is the point: **a request's
latency under load is roughly its number of blocking operations × 5ms.** A handler doing
1,590 reads waits seconds while anything else is busy, and a POST arriving mid-convoy waits
behind the lot. That is why the original measurement ("5.7s of linking delayed another
thread by 20ms") was true and still left this: it measured one in-flight request, not a
handler performing thousands of handoffs.

After caching: **3.5s → 368ms concurrent**, 1,590 → 90 reads per listing, and a warm
listing reads only the reading-list files.

**The entry here used to say a cache was impossible**: *"deliberately NOT cached across
requests — the polling exists to notice items that have just been wikified, so a cache
would break the feature it serves."* That is true of a cache keyed on TIME and false of one
keyed on the directory. An article becomes wikified by an ingest **creating its source
page**, which changes `wiki/sources/`, which invalidates this — **the thing the cache must
not hide is the thing that unavoidably invalidates it.** The validity key is
`(directory mtime, entry count)`, two syscalls, and it is sound because a source page is
**immutable once written**: the `raw_source → page` mapping can only change on a create,
delete or rename, every one of which moves the directory's mtime. The per-item `wikified:`
flag is still read from every raw file on every listing, deliberately — it lives in the raw
frontmatter, 90 reads rather than 1,500, and it is the other half of noticing.

The map is returned as a `MappingProxyType`, because it is shared between requests now and
a caller that mutated it would corrupt every later listing — enforced rather than
documented. And `()` (an unreadable directory) is never accepted as a key, or a transient
failure would freeze whatever map was in hand.

**One existing test had to be superseded, and the reason is worth keeping**:
`test_the_scan_does_not_grow_with_the_number_of_items` asserted the two source-read counts
were **equal**. Adding raw files does not touch `wiki/sources/`, so the second listing now
reads it zero times — the assertion the test was making is better satisfied than before,
while equality would pin the absence of a cache. The letter changed; the intent did not.

**The post-ingest chain walked the WHOLE WIKI after every article** (`session_touched_pages`,
`heal_pages(only=…)`, `_validate_ingest`'s `paths`). Reported as *"navigating while it is
ingesting an article has gotten painful. I think we're at the point when the architecture
needs to separate the tasks more."* Measured at 13,000 pages, run after every wikify:

    _validate_ingest   7.3s     whole wiki
    heal_pages         2.6s     whole wiki
    _rebuild_index     0.87s    whole wiki   (has to be — it builds the index)
    _fix_wiki_links    0.2s     whole wiki

**An ingest touches ~20 pages**, so almost all of ~11s per article was re-reading pages
the ingest never looked at, with navigation competing for the interpreter throughout —
measured at 21ms idle against 311ms during `heal_pages`. Scoped: **heal 2240ms → 4ms,
validate 483ms → 1ms.**

`_validate_ingest`'s own docstring already said it checked *"all new/touched pages"* while
the code read `wiki_pages()`, under a comment reading *"full wiki scan is safe — files are
small"* — true when written, false at this size. **The code and its own description had
drifted, and the expensive one won.**

**The sweep is not gone, it moved**, and that is what makes the scoping safe: `heal_pages()`
with no `only` still walks everything and still runs at **startup**, `/wiki/lint` is still
the whole-wiki link check, and `_validate_ingest({"full": True})` is still there. A defect
from anywhere is still repaired — just not re-repaired thirty times a day. The call site
passes `_touched or None`, so a session that recorded nothing gets the **sweep** rather
than silently checking nothing: wrong in the cheap direction.

`wiki_sections()` runs on every page VIEW and built a list of every `.md` in all four
directories to answer *"is this one non-empty"* — 19ms at 13,000 pages, about 40% of the
cost of rendering a page at all. `next` stops at the first entry.

**Two mutations came back MISSED and both were real gaps.** Reverting the call site to a
whole-wiki `heal_pages()` broke nothing, because the RESULT is identical and only the cost
differs — a scoping fix whose call site is untested silently un-applies itself, so a test
now drives the real chain and asserts an untouched page is left alone. And the
`wiki_sections` test asserted the old comprehension's *text* was absent, so a mutation
spelling the same waste differently walked straight through; it counts how many directory
entries are **consumed** now, which is the property that matters.

**The architecture question was asked and is answered "not yet", with numbers.** Separating
the ingest into its own process does fix contention — the GIL is per-process, and job
events already go through `.ndjson` files on disk, so the live view is decoupled already.
But it does not remove this waste, and it turns a **single-writer** wiki into a two-writer
one, which is exactly what the autolinker's cache invalidation assumes is not true (the
mtime backstop would become load-bearing rather than a backstop). Cut the work first,
re-measure, then decide. `in_flight()`, cancel and `on_done` are what a split would still
have to rebuild across the boundary.

**A successful GET was never logged, at any duration, and that is how 18 and 46 seconds
left no trace.** Reported as *"clicking Read page after successful ingestion is taking
like 18 seconds"* and *"hitting the back button took 46 seconds to return to the reading
list"*. The condition was `request.method != "GET" or resp.status_code >= 400`, so a
successful page view was invisible however long it took; `_SLOW_REQUEST_MS` existed and
only ever chose the **level** for lines already being written. That inverts this file's own
rule — an empty log was being read as *"the request never arrived"* when it could equally
mean *"it arrived and took 46 seconds"*. A request over the threshold is now logged with
its duration and `<< SLOW`, at WARNING. `_QUIET_PATHS` still wins, because a slow
`/inbox/list` would otherwise write a line every 8 seconds for as long as it stayed slow.

**And then the log answered it, the morning the slow line shipped** (`_tune_gil`,
`server.gil_switch_interval`):

    15:49:52  Tool call: update_section … barack-obama.md § Overview
    15:50:08  (the page request arrives)
    15:50:31  autolink: linked 62 title(s) in barack-obama.md (39.1s, 16702 titles)
    15:50:32  GET /wiki/sources/alissa-quart-… -> 200 in 23491ms  << SLOW

The request arrived **16 seconds into a 39-second autolink and finished one second after
it ended**. Not slowed in proportion — held, then released. That shape is the whole
finding, and no amount of reasoning from the symptom produced it; one log line did.

**It is not one long hold, and the earlier entry above is right about that.** A monitor
thread through a 53-second autolink at 16,700 titles saw a **max stall of 19ms** and zero
over 100ms. The mechanism is the MEDIAN: a thread asking for 1ms waited **6.35ms** to be
handed the interpreter back, *every time*. A request needing a few hundred of those round
trips pays seconds for a page that renders in 21ms on its own — measured at **133×** — and
**cutting `wiki_sections`' full directory glob moved it only 3213ms → 2786ms**, which is
what proves the multiplier is structural rather than anything in the handler. This is the
file's own "latency ≈ blocking operations × 5ms" rule, met from the other side: the fix is
not fewer operations, it is a cheaper handoff.

`sys.setswitchinterval` **is** that handoff, and it is a one-line setting:

    5ms (the interpreter default)   2496ms      <- what shipped
    1ms                              558ms
    0.2ms                            157ms      <- 16x

**It costs the ingest nothing.** The same autolink ran 56.5s / 36.7s / 38.5s at those
three settings — the work does not get slower, only more interruptible. A nonsensical
value is clamped rather than applied, because `0` spins and a large one recreates exactly
the stall this removes, and a typo in a performance knob must not stop the server booting.

**This does not retire the architecture question, it answers "not yet" with better
numbers.** A 39-second CPU-bound autolink inside the web server's interpreter is still the
thing to move, and a split remains the robust answer; this is what makes the machine usable
first, and it makes the split no harder.

**And the next log settled the rest of it: the remaining slowness is I/O**
(`_read_capture_for_listing`). With the GIL and scoping fixes deployed:

    14:39:19  autolink: linked 7 title(s) … (1.2s, 16901 titles checked)
    14:39:40  ingest progress: 7/22 listed pages done      <- 21s pacing sleep
    14:39:40  GET /reading-list -> 200 in 18043ms  << SLOW

**The autolink is 1.2s there, not 39s** — those fixes worked — and the 21-second gaps
between rounds are the ingest's own `max_rpm` pacing sleep, which releases the interpreter.
So the server was **mostly idle** while that request took eighteen seconds. That rules out
contention and leaves the thing three benchmarks here could not show, because a
warm-cache NVMe sandbox never will.

**Measured: one `/reading-list` load read 8.2 MB — 100% of the reading list — to display
a title and a 200-character excerpt per row.** `list_inbox` called `read_text()` on every
capture, and a capture is a whole news article. Bounded to a prefix: **1.8 MB, 4.6×**.

The rule is `_raw_frontmatter_items`' one function below, and the second fallback is the
one that matters: frontmatter that does not close inside the prefix makes every field a
guess, and **finding no qualifying body line inside the prefix would report
`has_content: False` for an article that HAS content** — hiding its Read button and making
a saved story look empty. Either reads the file. *The cheap path may be slow; it may not
be wrong.*

`tests/test_inbox_bounded_read.py` is an **oracle** test, `test_search_prefilter`'s shape:
it runs the original full-read logic beside the bounded one and requires every field of
every row to match across the shapes a capture takes — long article, fat frontmatter, a
body that only starts past the prefix, a fetch-failure placeholder, a frontmatter-less
paste, a `.url` file, an empty file. A faster listing that says something subtly different
is not a faster listing.

**And `test_inbox_listing`'s counter had to follow it**, for the same reason its equality
assertion did once before. It spied on `read_text`, which the prefix path does not call, so
it reported **zero** raw reads and claimed the files were never touched. It counts
`Path.open` now — and only `open`, because `read_text` is *implemented* by calling
`self.open`, so spying on both double-counts every full read, which is how the first
version of that change reported 800 source reads where there were 400.

**Three attempts failed to reproduce those numbers and that is recorded rather than
papered over.** On the development machine the same operations run in tens of
milliseconds: a 150KB page during `heal_pages` is 249ms, `/inbox` with a cold source-page
index is 63ms, `_raw_source_index`'s rebuild is 1ms. Every model came in 100–1000× too
fast. **The remaining difference is almost certainly I/O, not CPU** — this sandbox is
warm-cache NVMe, the live jail reads cold across ~13,000 pages plus up to 50 revisions each
in `.history`. The measurements above are of work genuinely removed; they are **not** a
claim to have explained 18s or 46s. The two instruments that will: the slow-request line
above, and `kill -USR1 <pid>`, which already dumps every thread's stack to
`server-stacks.log` and will name the exact line a hung request is sitting on.

**The mtime backstop stat()'d the whole wiki on every cache hit, and a whole-wiki relink
did it once per page** (`title_map_sweep`, `_in_title_map_sweep`). This entry stood for
months as *"still open, measured, and not fixed here"*, growing with the wiki from 13,208
stats to 20,000; it is fixed now, and the reason it waited is the useful part. `relink_all`'s
own comment says the map is built *"once, up front — every page reuses the cache"*, which is
true of the map and **false of the backstop**. Measured on a 20,000-page fixture:

    cache hit (the backstop scan)      127.3ms
    per ingest (~20 autolink calls)      2.5s
    whole-wiki relink, scanning alone   42.4 min

**Two changes, and only one of them is interesting.** `os.scandir` replaces
`Path.glob` + `Path.stat()` — the same syscall per file with no `Path` object and no glob
machinery per entry, which is **127ms → 36ms, a 3.5× win with literally identical
behaviour**. That loop runs on every cache hit over every page in the wiki, so its constant
factor *is* the cost; `resolve()` still only runs in the rare already-newer branch, so the
common scan stays stat()-only.

**The quadratic half needed an argument rather than an optimization, which is why a
throttle was refused and this was not.** The previous entry rejected a time-throttled
backstop because it would change a pinned behaviour — *a bypass write is detected on the
very next call* — and that reasoning was right. The difference is scope: a throttle gives
that up **everywhere and unconditionally**, while `title_map_sweep()` gives it up inside one
explicit block. **42.4 min → 0.01s** of scanning.

**Suppressing the scan there is sound, not merely faster, and the argument is one
sentence: inside the sweep the cache is maintained by the WRITING path.** Every write
`relink_all` makes goes through `_atomic_write`, which records the mtime it just wrote (so a
body-only write is vetted) and sets `_title_map_cache = None` outright when a title, alias
or `no_autolink` field actually changes. The scan exists only for writers that *bypass*
`_atomic_write`, and inside that block there are none from this thread. Both halves of that
are pinned by tests, because if either stopped holding the suppression would be **unsafe
rather than stale**.

**What it gives up is stated rather than implied:** a bypass write from another process
during the sweep is not noticed until the sweep ends. That is scoped to a block which
already assumes single-writer — this file's own ingest-split entry records that a two-writer
wiki *"is exactly what the autolinker's cache invalidation assumes is not true"* — so a
whole-wiki relink against a second writer is unsafe for reasons that have nothing to do with
this cache. A test asserts the bypass is invisible inside and caught the moment the sweep
ends, so the trade is declared.

**Thread-local, and deliberately not on `_tl`:** `init_session()` resets that, and a sweep
is not a session, so a relink that happened to start one would silently lose its suppression
mid-run. Being thread-local is what stops a relink on the job-queue worker switching the
backstop off for an ingest or a page view being served beside it.

**The call site is tested, because this is exactly the shape that un-applies itself.** This
file already records that reverting the scoped `heal_pages(only=…)` call site **broke
nothing** — the result is identical and only the cost differs. So a mutation removes
`title_map_sweep()` from `relink_all` and a test drives the real sweep, asserting every
`_build_title_map` call inside it saw the flag; the assertion counts `os.scandir` calls
rather than timing them, for `test_inbox_listing`'s reason.

**Scope, stated so it is not mistaken for more:** the 42 minutes removed is *scanning*, not
the relink — the sweep still does its real linking work, which is the quadratic cost
`_relink_all_impl`'s own docstring describes. The per-ingest autolink path keeps the scan and
is 3.5× cheaper rather than free, because an ingest genuinely is not the only writer. Cold
build is unchanged at ~0.64s/20,000 pages.

**A reading-list row is identified by its filename, never by its position.** Clicking
Wikify on the second item started wikification on the first. Rows were addressed as
`item-<n>`/`wikify-<n>`/`progress-<n>`, numbered by Jinja's `loop.index` at render time —
and the poll above **prepends** newly-arrived rows, numbering them against the *fresh* list,
so a new arrival and the original first row both became `wikify-1`. `getElementById` returns
the first in document order, which is the prepended one, so what you see as item #2 drove
item #1. Mostly that was confusing rather than harmful, because every server call already
sends the filename: the right article was ingested, archived and deleted throughout.
**`saveEdit` was the exception and it lost data** — it read `edit-body-<n>`, resolved to
another row's textarea, and POSTed that content under the right filename, overwriting one
`raw/` file with a different row's box. `rowFor(name)`/`partFor(name, sel)` scope every
lookup to the row carrying that `data-name`, and the positional ids are gone so two of each
cannot coexist again; `dataset.name` is compared directly rather than through a CSS
attribute selector, because a filename can carry quotes and brackets that would need
escaping. `tests/test_inbox_row_identity.py` has both halves — a structural assertion that
no lookup is positional, and Playwright driving the real helpers (lifted out of the template
by regex, so they cannot drift from what ships) against a document holding the duplicate-row
condition. It launches whatever chromium is on disk by `executable_path`, since the pinned
playwright build and the installed browser build drift apart and the default launch then
tells you to download one.

**`/inbox/add` must never destroy an existing item** (`_raw_items`, `_find_existing_capture`,
`_dupe_url_key`, `_unique_raw_name`). Asked *"does the reading list notice if I try to add a
duplicate item?"* — it did not, and the reason that never showed up as duplicate ROWS is
worse than duplicate rows would have been. The destination filename is derived
deterministically (from the URL, or from the first 60 characters of pasted text), so a
second add resolved to the same path and `_atomic_write` **silently overwrote it**. All
three measured, all three answering `{"ok": true}`:

- **Re-adding a URL reset `wikified: true` to `false`.** An article already folded into the
  wiki came back as unread, and wikifying it again is another ~40-minute ingest at
  `max_rpm: 1` of a source already ingested.
- **Re-adding a URL whose text you had pasted in by hand replaced that text** with an empty
  `fetch_failed: true` placeholder. The paste was gone — the same class as the save-failure
  bugs above, from the opposite direction.
- **Two genuinely DIFFERENT articles pasted from one site collapsed into one file.** The
  slug is the first 60 characters, and a news site's chrome ("Skip to content Skip to site
  index Sections Search Subscribe for $1 a week Log in Today's Paper World U.S. Politics…")
  runs to **151** before the headline. The first article was destroyed, silently.

The rule the three share: **editing is a separate route, so the add path has no business
overwriting anything.** A story already here is either a duplicate — reported, never
rewritten — or a different story whose slug collided, which gets `-2`. One deliberate
exception, and it destroys nothing: a capture that fetched NOTHING and has no body is what
re-adding the URL is *for*, so that retries the fetch.

**FIVE doors into the reading list each had their own copy of the capture** (`_capture_article`,
`_fm_line_value`, `_raw_frontmatter_items`). Asked *"any reason why the ios share sheet
lobotomize button would time out?"*, which sent me reading two paths the suite had never
once called — and then *"do we need all those routes to do the same thing? web is that
different than shortcut method?"*, which is the better question and the one that fixed it.

**The entry points genuinely differ and cannot be merged:**

| door | why it exists |
|---|---|
| `/inbox/add` | own origin, session cookie, POST JSON. Also takes pasted TEXT |
| `/save` | must be a GET answering with an image — the bookmarklet runs on the article's origin, where CORS blocks `fetch` and a POST outright |
| `/api/push` | POST + `Authorization: Bearer`, for the iOS Shortcut and any client; no session exists |
| `/api/inbound-email` | a mail provider's webhook |
| `/inbox/clip` | a GET that fetches synchronously and reports whether the full text arrived |

**The work behind them was identical and written five times, and every bug in the family
came from exactly that.** Four defects, each present in some subset:

- **The duplicate check disagreed.** `/inbox/add` compares `_dupe_url_key`; the other four
  compared the stored `url:` **verbatim**. So a story shared from iOS with `?utm_source=`
  on it was deduped by the web form and **saved as a second copy by the share sheet** —
  one reading list, two answers about what the same story is, and the share sheet had the
  wrong one. `/inbox/clip` had no duplicate check at all.
- **A fetch that could overwrite a paste.** `_fetch_and_patch` without `expect_body` skips
  its staleness check entirely, and only `/inbox/add` passed it. The documented failure is
  "paste, save, wait for the fetch, and the pasted story is gone".
- **`title:` interpolated unescaped**, on the two doors a stranger can reach: `/api/push`
  (a Shortcut's title) and `/api/inbound-email` (an email SUBJECT). One double quote ends
  the scalar; **one newline injects a frontmatter field of the sender's choosing** —
  `wikified: true` marks an article ingested, `url:` repoints it. `fm_quote` exists for
  this and escapes `"` and `\`, but **cannot help with a newline**, because every reader
  of this frontmatter parses it line by line: collapsing whitespace first is the half that
  was missing, and `/api/push` wrote `source` and `author` bare with no quoting at all.
- **Each minted its own collision filename** instead of `_unique_raw_name`, and
  `/api/inbound-email` and `/inbox/clip` wrote with `dest.write_text()` — bypassing the one
  write chokepoint, so no atomic replace and none of the ownership inheritance that lets
  this tree be written by root beside a server running as another user.

So: three transports, one behaviour. `/inbox/add`'s **pasted-text** branch is deliberately
*not* folded in — no URL to normalise or dedupe, dedupe by body instead, and the text is
stored verbatim with no frontmatter — and a test says so, so it is not mistaken for a
missed copy. The empty-capture refetch exception became shared behaviour rather than the
web form's alone: an article whose fetch failed could not be retried from the share sheet,
which answered "Already saved" and left the empty item sitting there, and the reasoning for
that exception never had anything to do with which door you came through.

**A paste of nothing but links is a BATCH of articles, not one note** (`_split_url_batch`,
`_add_url_batch`, `_MAX_URL_BATCH`, `batchSummary`). Asked for by someone reading the NYT
app on a phone: *"The share sheet is like 3 clicks, with a big slow step, away. Is there a
way to access my NYT saved list or something?"*

**There is no NYT saved-list API** — the developer program is public-content APIs (Article
Search, Top Stories, RSS) with no account-scoped endpoint and no user OAuth, and reaching
the list needs a logged-in session cookie.

**This entry used to present the batch paste as the ANSWER to that question, and it is
not.** Replying *"so the cheap phone-side move is Copy Link into a running note, then one
paste here"* answered a question nobody asked: *"i dont understand what you built. i have
to copy the url and switch to the web page and add the thing to lobotomy? fuck that..."* —
correct, and the right objection. The ask was for the saved list to BE the queue, which
means one tap in the app and nothing afterwards; a paste on the desktop is more work than
the share sheet it was meant to replace. **A true finding ("no API") does not license
substituting a chore for the feature** — the honest reply is that it needs the session
cookie, with the costs named, not a different workflow presented as a win. The batch paste
is kept because it is cheap, tested and occasionally handy, and it is **not** a fix for
the share-sheet cost. Until it existed a multi-link paste produced a SINGLE junk item:
`is_url` required
`"\n" not in content`, so twenty links became one pasted note whose filename was the first
60 characters of the first URL.

**The discriminator is the whole safety argument.** Every non-blank line must be a bare
URL, and there must be at least two. An article that merely CONTAINS a line with a URL on
it must never be split into pieces — destroying a paste is what this route has already
been repaired for three separate times, and a batch rule that fired on prose would be a
fourth. One URL is not a batch; it is the existing single-URL path, untouched. An explicit
`filename` opts out, because naming one file and handing over twenty URLs is ambiguous and
the unambiguous reading is *this is one item*.

**A batch has three outcomes at once** — saved, already here, failed — so it reports per
URL rather than as one verdict: collapsing them is how twenty links report "ok" while
three went nowhere. One bad URL cannot lose the rest. And it is **capped at
`_MAX_URL_BATCH`**, because `_fetch_and_patch` spawns a thread per capture, so an
unbounded paste fans out one concurrent fetch per URL at one site, each with a 15-second
socket timeout; the overflow is reported rather than silently dropped.

**`batchSummary` is a function for one reason, and it is this file's oldest trap.** The
first test asserted that the string `"Not saved:"` appears in `saveToInbox`. It does — and
a mutation replacing the condition around it with `if (false)` left the string untouched,
so the test passed over a batch that had stopped naming its failures entirely.
`mutate.py` reported MISSED and was right. **The fix is the one that always works: make it
something a test can CALL**, which is why the summary is lifted and run under `node`
rather than grepped. That is the fourth time this file has recorded the same trap.

**A URL lookup now reads frontmatter, not whole articles.** Both copies called `read_text()`
on every file in `raw/` to compare one field; measured at 600 captures that is ~60MB of
reads per save. A bounded 8KB prefix covers it, and frontmatter that runs past the prefix
**falls back to a full read** — being wrong about whether an article is already here is
precisely how `/inbox/add` destroyed one, so the cheap path must never answer "not saved"
for something that is.

**Not the reported timeout, and that is stated rather than implied.** Measured: `/api/push`
answers in 5–68ms idle and ~1.1s during the heaviest end-of-ingest load at the live wiki's
scale (`heal_pages` 8.3s + `_validate_ingest` 5.0s + `_rebuild_index` 1.3s, all four passes
running back to back after every wikify). The bookmarklet's own deadline is 6s
(`setTimeout(f, 6000)` around an `<img>` beacon to `/save`), which does not match "longer
than six seconds" either. **The one mechanism here that can hold a request for tens of
seconds is `/inbox/clip`'s synchronous `_clip_fetch`** — a foreign site that accepts the
connection and then trickles holds the request past the 15-second socket timeout, and no
server-side efficiency fixes that. It is left synchronous because the page's contract is to
say whether the text arrived; changing it is a decision, not a repair.

**And then the timeout WAS reproduced, with a log, and it was neither route's own cost**
(`_capture_lock`, `_BEACON_THREAD`, `bookmarklet_macro.html`). Reported as *"it loads a
blank page pointing at lobotomy, then eventually snaps back to the actual article"*, then
*"im getting duplicate tabs open to the nyt stories, and then 2 identical items appear in
the reading list."* One chain, four links, and **only two of them are on the server**:

    20:36:24  beacon issued (its own &t= cache-buster dates it)
    ~20:36:30 the bookmarklet's 6s deadline fires
    20:36:52  POST /chat/send -> 200 in 38290ms
    20:37:01  autolink: linked 49 title(s) (44.4s, 15688 titles checked)
    20:37:02  both requests answer: beacon 200, navigation 302

- **`/save` did the capture before answering**, so a beacon sat behind a 44-second
  autolink. It answers first now and captures on a thread — and **nothing is lost by
  that**, because a beacon's reply is a 1×1 GIF: the `msg` the synchronous path computed
  was never visible in this mode. The auth check and the empty-URL check stay in front of
  the thread, or a stranger's GET queues work.
- **The bookmarklet treated a timeout as a failure.** Its deadline called `f()`, whose
  first move is `window.open` — **blocked, because a `setTimeout` carries no user
  gesture** — so it fell through to `location.href` and navigated the *article* tab to
  `/save`. That is the blank page, and `/save`'s redirect is the snap back. **A slow
  server is not a blocked beacon:** `onerror` means the request never arrived and there is
  something to recover from, so it keeps the fallback; a timeout means we do not know, and
  acting as though it failed is what opened the tab and lost the reader's place. The timer
  says "Still saving to Lobotomy…" and waits, with the deadline at 20s rather than 6.
- **Then both requests saved the article**, one second apart, because check-and-write was
  not atomic: each looked for a duplicate before the other had written. `_unique_raw_name`
  kept it from being an *overwrite* — the protection above working — so the result was two
  reading-list items rather than one destroyed story. `_capture_lock` closes it; the
  validation stays outside the lock and `_capture_article_locked` is the body.

**The browser's half cannot be fixed from here**, which is the part worth remembering: a
bookmarklet is a `javascript:` URL already dragged into someone's bookmarks, so a change to
the macro reaches nobody until they re-drag it. That is the whole argument for fixing the
server side too rather than only the timer.

**Nothing validated the bookmarklet, and it is the one script here that ships by hand.**
`tests/test_template_js.py` runs `node --check` over every inline `<script>`, which proves
the *generator* parses and says nothing about the string that generator builds one
concatenation at a time. `tests/test_bookmarklet_js.py` lifts the `var bm = …` expression,
evaluates it in node with the template's two variables supplied, and asserts the result
parses (`new Function`) and behaves. Two traps in it, both the fixture's fault rather than
the code's: `index("setTimeout")` finds the **toast's** own two-second remove timer, not the
deadline, so two assertions failed against the wrong code while
`test_the_guard_still_fires_once` *passed* on `d=1` text belonging to the `f()` that happens
to follow it. `_deadline()` takes the last one and refuses to return the toast's.

**A backgrounded capture outliving its temp wiki writes into the repo's real `raw/`, and
the harness cannot catch it.** `TempWiki` compares `RAW_DIR` on **exit**; this thread writes
after that, so five test stories reached the working tree with the suite green — the exact
failure that guard exists to prevent, arriving through the one door it has no view of. The
thread is named (`_BEACON_THREAD`) so a test can join it, the join is registered **last** so
LIFO cleanup runs it **first** — before the `RAW_DIR` rebind is restored — and a mutation
holds the name, since an anonymous thread silently reopens the hole.

**`_normalize_capture_url` does not do URL normalization in the sense you would assume** —
it unwraps Firefox's `about:reader?url=…` wrapper and nothing else. A comment here claimed
it handled tracking links and the two tests asserting that failed. `_dupe_url_key` is the
comparison key: scheme, `www.`, host case, trailing slash, fragment and known tracking
parameters come off. **Compare normalized, store verbatim** — the same rule as `_norm_prose`,
because the Original-article link has to go where the user actually saved. The tracking list
is fixed and short on purpose: plenty of sites put the article's identity in a parameter
(`?id=`, `?story=`), and merging two articles loses the second exactly as the overwrite did.

`_raw_items()` is deliberately separate from `list_inbox()` and is **not** on the 8-second
poll — the per-file frontmatter parse is paid once when you save a story. `add_story.py`
already refused to overwrite (`if dest.exists(): return 1`); the web route, the one anybody
actually uses, had no check at all.

**The reading list's status markers, colours and filter** (`.wikified-badge`,
`.act-btn.wikipage`, `markRowWikified`, `applyFilters`). Three complaints at once, and the
most expensive thing was none of them.

- **"The Wikified tag is smaller than a button and sometimes I can't hit it."** It was
  `font-size: 10px` in `padding: 1px 6px` — about 14px tall against the ~44px a finger
  needs — **and it was a link**, so the element too small to hit was also the only way to
  reach the page the article became. It is a marker now; the clickable job moved to a real
  `.act-btn` in the action row at the same size as every other control.
- **"The colours are confusing, do they mean something?"** Partly, and the confusing part
  was real rather than taste: `--accent` blue was Read AND Wikify — the free instant one
  and the one that spends ~40 minutes and a per-day quota, identical to look at — while
  `--success` green was Archive (an action) AND the Wikified badge (a state). One meaning
  per colour now: blue the free primary action, grey neutral and reversible, **amber the
  expensive one**, red destructive, **green a state and never an action**. `--warn` had to
  be added to all three theme blocks — a button that vanishes in dark mode is worse than a
  confusing one.
- **A status filter** (All / To read / Wikified). The trap is that search already wrote
  `style.display` directly, so clearing the search box set every row visible including the
  ones the filter had hidden. **`applyFilters()` is the only writer** and reads both
  predicates — the same "one answer in one place" shape as `_write_route`. It also owns the
  count, because the poll used to overwrite that whole element and would have deleted the
  span it writes into.

**Found while doing it, and worse than any of the three: nothing disabled Wikify on an
article already wikified.** `item.wikified` rendered the badge and nothing else, so one
click on a finished item started another ~40-minute ingest re-folding the same source into
the same pages — and the badge was the only thing saying it was done. Marking a row
wikified is now one helper (`markRowWikified`) called by both paths that reach that state,
the 30-second poll and `wikifyItem`'s own completion; each had its own copy of the badge
code, and the half missing from BOTH was the disable. `saveEdit` removes the View page
button along with the badge, since that page was built from the text the edit replaced.

**Both renderers, always.** Every row exists twice — the Jinja loop and the poll's prepend
path — so a change to one is a bug in the other, and the tests assert the pair.

**A saved article waited on a SECOND request to find out what had just been saved**
(`_inbox_item`, `_new_inbox_item`, `itemRowHtml`, `insertItems`). Reported as *"what can
we do to make the reading list update immediately? When I add an article, it doesn't show
up in the list for a while. Sometimes I can't tell if the server is frozen or if the add
didn't work or what."* Two complaints, two unrelated defects.

**Measure first, and the obvious suspect was innocent.** `list_inbox` reads every raw file
with an unbounded `read_text` and uses only the frontmatter, three body lines and a
boolean — which looks like the bug. At **222 captures / 7.2 MB it is 25ms**, so it is not.
The cost was never the listing's size; it was that the row waited on a second request at
all. `/inbox/add` answered `{"ok": true}` and the browser then asked `/inbox/list` to
describe the one file the save already had in its hand, behind whatever else the
single-worker server was doing.

So `/inbox/add` returns the row. `_inbox_item` was **hoisted out of** `list_inbox` rather
than copied, so the row the browser inserts cannot differ from the row the next poll would
draw — `first_desc_line`'s reason exactly, and a test asserts the two are equal rather
than merely similar. Three things it had to get right: a brand-new capture cannot be
wikified or in flight, so neither the queue nor the source-page map is consulted and the
empty dict and a *raising* callable say so out loud; a duplicate returns no row, because
nothing was written and inserting one would duplicate a row already on screen; and a row
that cannot be built does **not** fail the save, since the article is on disk and the poll
will draw it — losing the save to a rendering error trades the thing that matters for the
thing that does not. On the browser side `itemRowHtml`/`insertItems` are the poll's own
insert, hoisted: saving had no renderer at all, so this is two paths becoming one rather
than a third copy.

**The second complaint is the search spinner again, in the same words.** There was no busy
state on Save — a save behind a running ingest looked exactly like a save that had done
nothing. It disables and says "Saving…", clears that in a `finally` (a throw that left it
reading "Saving…" for ever is the frozen-server appearance this exists to remove), reports
a failure instead of swallowing it, and the new row is scrolled to and marked for 2.5s —
green, because green is a **state** here and never an action, and a saved row at the top
of a 222-item list is off screen on a phone.

**And an article added from the PHONE reaches an open tab only when that tab asks.**
`visibilitychange` was the only trigger, and it is not the one that fires when you come
back from the iOS share sheet or a back-navigation: that restores the page from the
**bfcache**, where the page is resumed rather than loaded and `pageshow` (persisted) is
the event that says so. Without it the list you return to is as stale as the moment you
left it, up to the 30s idle interval — which is the shape of "it doesn't show up for a
while" when the article was added from somewhere else. `pageshow` and `focus` now join
it; `schedule(0)` clears the pending timer first, so three events arriving together are
one poll. **Polling faster is the wrong fix and an expensive one** — this project has
already filled a disk with its own poll volume — so these are events, not a shorter timer,
and a test pins `IDLE_MS` at 30s so nobody "fixes" it that way later.

**Every browser test had been skipping, and a skip reads as "nothing to run here."**
`harness.launch_chromium` is one launcher for all six modules that each had their own
copy, and every copy globbed `chromium*/chrome-linux/chrome`. The images in use ship
`chromium-<n>/chrome-linux64/chrome` and
`chromium_headless_shell-<n>/chrome-headless-shell-linux64/chrome-headless-shell`, so none
of the globs matched, the launcher reported *"chromium unavailable"* — **with a working
chromium sitting right there** — and **65 tests silently stopped running**, including
every assertion about this page's own JavaScript. It now globs the browser root for
anything executable and chromium-named, rather than guessing at a layout that keeps
moving.

**`mutate.py` reported that fix MISSED, and was right to.** Break the launcher and the
tests go back to skipping, which no runner counts as a failure — the defect and its own
symptom are the same thing. `tests/test_browser_launcher.py` is the answer: it finds a
chromium by walking the directory **without** the launcher's globs, so the check is not
circular, and FAILS if one exists that `launch_chromium` cannot start.

**A fresh container used to report ~130 failures that had nothing to do with the code,
and the cause was one captured path** (`auth._user_file`, `TempWiki._bind_auth`).
`wiki/.user.json` is gitignored, nothing in the suite created it, and every route behind
`require_login` answers *"This server needs setting up first."* without it — so the suite
silently depended on an artifact a developer happens to have, and creating an account
locally was the workaround for three separate recordings of this entry.

**Nothing in the suite could create one, which is the part that explains the rest.**
`tools/auth.py` built its three files from a `WIKI_DIR` computed at import from its own
location, and nothing rebound it, so this was the one module `TempWiki` could not reach.
Two costs, and the second is the expensive one: every settings write and login attempt
from any test landed in the REAL tree (measured — a smoke test of the MCP endpoint put two
API keys into the developer's own account, and the harness's exit check is what noticed),
and the suite could not set up auth state in isolation at all. Resolved at call time now,
the harness rebinds it and writes a verified account per temp wiki, and **132 failures + 9
errors became 0** with the file deleted. The scrypt hash is computed once per process
rather than per test, which is why it costs nothing measurable.

The count is worth keeping because it moved: recorded as 92, then 109, then 132. It is
"how many tests touch a protected route", not a constant, so a dependency on a developer's
artifact gets more expensive with every test added.

**And then the bar those controls live in overlapped itself on a phone** (`.topbar-*`,
`.status-filter`, `.more-btn`). Reported with a screenshot at iPhone width: *"This is
kinda a mess on iPhone. Maybe dripdowns for the filters?"* — the count rendered
*underneath* the filter buttons and "Wikify All" sat on top of "+ Save".

**Nothing was too small; everything was too wide and nothing was allowed to move.** One
`display:flex` row, no `flex-wrap`, and `flex-shrink: 0` on both groups. A flex row that
may neither wrap nor shrink does not scroll either — it overflows, and `position: sticky`
with a background then draws the pieces over one another. Six controls plus a title need
~426px and the phone has 390.

- **The bar wraps**, and search-plus-filter carries a `flex-basis` so it takes a line of
  its own rather than crushing the row.
- **The three segmented filter buttons became one `<select>`.** The old comment argued for
  buttons so the current state is readable without opening anything and each is a full tap
  target — **a native select satisfies both**, since its own label *is* the current state
  and iOS gives it a full-height control, while costing one control instead of three on a
  bar with room for one. **One control, not a select for narrow and buttons for wide:** two
  controls for one piece of state is two things to keep in step.
- **Archived and Wikify All exist once in the DOM** and are revealed two ways — inline on a
  wide screen, behind a ⋯ button on a narrow one. Rendering them twice and hiding a copy is
  the two-renderers bug above, deliberately.

**`<details>` was the obvious vehicle for that menu and is the wrong one.** A closed
`<details>` hides its own content in a way the cascade cannot reliably undo: current Chrome
uses `content-visibility` on `::details-content`, which a `display: flex` on the panel does
**not** override, while older engines use a `display: none` rule that it does. Measured
both ways — so the wide-screen layout would have depended on the browser's *version*, and
the browser this report came from is an iPhone's. A plain button and an `open` class has no
such ambiguity, and the outside-click and Escape handlers were needed either way.

**The test is on the rendered PAGE, not on the stylesheet**, because every assertion worth
making here is geometric: the old CSS was perfectly valid, so no rule-level check could
have found this. `tests/test_inbox_topbar_layout.py` renders the real `/inbox` route and
measures boxes in a real browser at 390×844 — no horizontal overflow, no two topbar
children intersecting, nothing outside the viewport.

Two traps in that fixture, both worth copying. **Playwright matches the LAST registered
route first**, so the catch-all that answers the page's polls with `{}` must be registered
*before* the page's own route — the other way round it served `{}` for the **navigation**,
and all eleven assertions failed looking for elements on a page that was never the reading
list. And a mutation reported MISSED turned out to be right: `flex-basis: 100%` on the
narrow filter row measured **identically** with and without it, because `flex: 1 1 200px`
already wraps there. The line was dead, so the mutation went rather than the test — *a
MISSED mutation is a question about whether the guard is load-bearing, not automatically a
demand for another test.*

**One label for a tool call, in every view that shows one** (`tool_arg_preview`,
`window.agentEventLine`). Asked whether the chat log and the reading-list log differ, then
narrowed: *"it's the chat log for AFTER an ingest is complete that does not display
sections."* Fifty lines of `⚙ update_section wiki/entities/alberta.md` against a handful of
pages, with no way to tell which section any of them touched.

**The live view was never wrong; the record of it was.** Three places built this label.
`agent.py`'s `/chat/events` stream and its debug log both appended `§ <section>` and always
had; `serve.py`'s saved display log took `args["path"]` and nothing else, so a turn that
read `update_section …/alberta.md § Overview` while running redrew from history without the
section the moment it finished. `tool_arg_preview()` is the only builder now, and `serve.py`
imports the NAME — `agent.foo` there is a `NameError`, and `save_history` wraps its parse in
a `try/except` that swallows everything, which is exactly how such a mistake stays invisible.

Two more drifts fell out of the same comparison:

- **The gear was a bug, not a style difference.** `chat.html` rendered the same `tools`
  array with two different map expressions — one prefixing `⚙ `, one not — and both ran
  over the whole array, so whichever event arrived LAST decided how every earlier line was
  drawn. **A single retry stripped the gear off every tool line above it**, which is why
  the pasted chat log had none while the reading list's had one per line. The icon lives in
  the TEXT now and one `renderTools()` draws the list.
- **The retry wording differed and the reading list had the worse half**: `"Retrying in
  60s…"` against `"AI busy — retrying in 60s (attempt 1/60)"`. Seven of the first in a row
  say nothing about whether anything is happening; seven of the second count 1/60 to 7/60
  and name the cap. The better one was on the page nobody watches during a wikify.

`inbox.html` also went through `innerHTML` **without escaping**, on a string containing a
path the model chose; `chat.html` had escaped since it was written. Both escape now.

**The path in each line is a link, to the SECTION where there is one** (`toolLineHtml`).
The logs name the file every write touched and reading one meant copying the path into the
URL bar by hand. The line already says which section was edited, so that is where it lands:
`update_section wiki/entities/alberta.md § Overview` links to
`/wiki/entities/alberta.md#overview`. python-markdown's `toc` extension gives every heading
that id, and `_headingSlug` reproduces its rule — drop everything that is not a word
character, whitespace or hyphen, lowercase, collapse runs to one hyphen. JS `\w` is
ASCII-only where Python's is not, so an accented heading can slug differently; that costs
nothing, because a wrong anchor lands at the top of the right page, which is where no anchor
would have landed.

**Escape first, then build the anchor from the parsed pieces.** Every string here — the
path, the section name — is one the MODEL chose. The display text goes through `_esc` and
the href is assembled from a restricted character class, so `wiki/entities/<script>…</script>.md`
matches no path, is never linked, and renders as escaped text.

Three views show these lines and one function links them: the chat page's live stream, the
reading list's progress block, and the chat page's COMPLETED turns — which come from Jinja
rather than the event stream and need their own pass, scoped to `.tool-list.static` so it
can never re-process a list the live renderer owns. That third one is the same view that was
missing the sections to begin with.

**A tool line is written whether the call SUCCEEDED or was refused, and linking it turned
that ambiguity into a false claim.** Reported as a link that 404s:

    ⚙ create_file wiki/entities/2026-r-a-f-fairford-bombing-plot.md

The page did not exist and never had. The agent called `create_file` for the event page
BEFORE the source page existed, `create_file` refused — *"create the source page first"* —
and the line appeared anyway, because the event is emitted whatever the tool returned. That
was merely vague until the path became a link; **a link asserts the page exists**, so
making these clickable turned a vague line into a wrong one. My regression, from the commit
before.

The outcome was already known at the yield and already recorded in `_session_tool_calls`;
it just never reached the view. The event carries `ok` and `why` now, a refused line is
marked `✗` and says why, and `toolLineHtml` refuses to link it — **a 404 is worse than
plain text, because it claims otherwise**. The saved display log gets the same treatment by
pairing each call with its `{"role": "tool", "tool_call_id": …}` result, already in the
transcript; a missing id counts as success, so a provider that omits one gets today's
behaviour rather than every line marked failed.

**Two of the four mutations for this were MISSED on the first run, and both were the tests'
fault rather than the code's** — the same shape twice, worth keeping:

- *A fixture that cannot reach the code it names proves nothing.* The no-link test used
  `"✗ create_file  wiki/entities/x.md  — refused"`. The linking regex is anchored at
  end-of-string, so a trailing reason means it never matched **at all** — the `✗` guard was
  never exercised and removing it changed nothing. The line has to END in the path, and the
  test now also asserts the unmarked form IS linked, which is what proves the fixture
  reaches the guard.
- *Testing the renderer is not testing the producer.* Every other test here built the event
  dict by hand. Setting `"ok": True` in `agent.py` broke nothing, because no test had ever
  driven the real loop. `EventContractTest` scripts the model's replies through
  `_post_with_fallback` and reads what `stream_agent_turn` emits. It neutralizes exactly one
  config key — `inter_request_delay: 5`, two requests a test, four tests, **41 seconds** —
  because `mutate.py` pays for the whole suite once per mutation.

**A test that greps for a string the code and a COMMENT both contain proves nothing.** The
first assertion here checked that `"attempt "` appears in `base.html` — it does, in the
comment explaining this bug — so `mutate.py` deleted the attempt counter from the code and
the test still passed. It runs the lifted function under `node` now and reads the output.

**A `fetch` must get JSON back even when it is refused** (`_wants_json`,
`_auth_required_response`, `apiFetch` in `base.html`). Reported as *"I copied and pasted an
article and can't save it"*, with the message `Save failed: JSON.parse: unexpected
character at line 1 column 1 of the JSON data`. The session had expired, `require_login`
answered **302 to the login page**, and **`fetch` follows a redirect transparently** — so
the browser got the login page's HTML with status **200**, and `await resp.json()` died on
the `<` of `<!DOCTYPE`. The user's pasted article was still unsaved in the textarea, and
the only thing the message told them to do was nothing.

`require_login` now answers **401 JSON to a fetch and keeps redirecting a navigation**,
which is not a detail — drop the redirect and nobody can log in, so both sides are pinned
by tests. Three independent signals say "this is a fetch" (`X-Requested-With`, a JSON
body, an Accept header preferring JSON), because a request need only match one.

That fixed the auth case on all 52 protected routes at once: a parseable 401 reaches each
site's existing `data.error` branch, so "Archive failed: Unknown" became "Archive failed:
Your session has expired — sign in again."

**And then the same bug was reported a third time, from the wiki page editor, because
that reasoning was only half right.** The entry here used to claim the server fix had
covered the ~30 untouched `resp.json()` sites. It covered *authentication*. A reply can
fail to be JSON for reasons the server never sees — a proxy's HTML 502 or 504, a request
that never arrived, a response cut off mid-flight — and every one of those sites still
turned that into "unexpected character at line 1 column 1". **Leaving a known-broken
pattern in thirty places because the commonest cause is handled is how one bug gets
reported three times.** All 28 live sites now go through `apiFetch`, and
`tests/test_no_bare_json_parse.py` fails on a `.json()` call on any response in
`tools/templates/`, and on a plain `fetch` anywhere but the two chat STREAMS, whose bodies
are read with a reader and must not be buffered as text.

Two things that fell out of the sweep. `deleteItem` removed the row whatever the server
answered, so a refused delete looked like a successful one until the next poll put the row
back. And `tests/test_hovercards.py` lifts the card script out of `wiki.html` to run it —
once that script called `apiFetch`, the lift had to bring the helper too, or six tests fail
with a `ReferenceError` that has nothing to do with hovercards.

**The wiki page editor had no test at all** — 808 tests and `/api/wiki/<path>/save`, the
route behind the Edit button on every page, was never once called by the suite.
`tests/test_wiki_save_route.py` covers it now: the text reaches disk, the revision is
labelled `user-edit` and holds the content from BEFORE the edit, the result is autolinked,
a retitle is visible to the autolinker (which is why the route uses `_atomic_write` rather
than `p.write_text`), bad paths and logged-out saves are refused, and a failure answers in
JSON. Note the deliberate ordering it pins: `_atomic_write` runs BEFORE the autolink, so a
linking error leaves the page saved — losing the user's text to a link would be worse.

Two more defects fell out of looking at the save path, and the second is worse than the
reported one:

- **An unsaved edit lived only in the textarea**, and the commonest failure (an expired
  session) is fixed by LEAVING the page. `stashDraft`/`loadDraft`/`clearDraft` keep it in
  `localStorage` until the save lands; every access is wrapped, since storage can be absent
  or throw and a draft is a convenience — the file on disk is the record.
- **`editItem` swallowed its load error and left the textarea EMPTY**, which presents a
  failed load as an empty file. Saving that box would have written the article away to
  nothing. It closes the editor now, and `saveEdit` refuses a textarea that was never
  filled from disk.

`tests/test_api_auth_responses.py` has all three: the server's two answers, a structural
half over the templates, and Playwright running the real lifted `apiFetch` against the
exact responses — HTML-200, 401-JSON, 502-page, good JSON. It serves from a **real origin**,
not `set_content`, for the same reason the hovercard tests do: on `about:blank` a relative
`fetch('/api-test')` has no base and throws, and the first run of this module failed that
way for a reason unrelated to the code.

**A lone UTF-16 surrogate in pasted text lost the whole story** (`_atomic_write`'s
`errors="replace"`, and the same on serve.py's content reads and writes). This is the
answer to "the can't-add-the-story-content error, every 4-6 stories", and it was found by
**fuzzing `/inbox/add`** after reasoning from the symptom had failed three times.

A copy that truncates an emoji leaves half a surrogate pair. **JSON permits it and UTF-8
refuses it**, so the request parsed fine and then the write raised, which surfaced as a
bare 500 — and the pasted article was gone. Intermittent exactly as reported, because it
depends on the characters in what you paste, not on the route, the session or the page.

Two things worth keeping from how it was found:

- **Every hypothesis reasoned out from the symptom was wrong**, and each was disproved by
  measurement: a long autolink does NOT stall the server (5.7s of linking delayed another
  thread by 20ms, so the GIL is not the mechanism); the save routes answer 200 JSON for
  plain text, code spans, fenced blocks, unicode, no frontmatter, an empty body and a
  100KB page; and a days-old paywalled capture with `fetch_failed` accepts a long paste.
  Fuzzing the input found in one pass what three rounds of reading the code did not.
- **The same fuzz found two more**: a filename over 255 bytes raised `ENAMETOOLONG`, and a
  non-string `content` raised `AttributeError`. All three arrived as the same bare 500,
  which is why one report covered three bugs.

`errors="replace"` is a deliberate trade at the single write chokepoint: one `?` in place
of a character that was already garbage, against losing the save. Content reads take it
too, so one bad byte in a raw file cannot 500 the page that renders it. **Config, auth and
other state files stay strict** — a replacement character in a password hash or an API key
is corruption to be noticed, not smoothed over.

**An empty log is only evidence if every arriving request would have logged.** A failing
save showed *"the server log has the traceback"*, the log was empty, and that could not be
read either way: the request may never have arrived, or it may have arrived and nothing
logged it. Both halves were wrong and both are fixed.

- **`apiFetch` asserted what it could not know.** It gave the traceback message for ANY
  status >= 500, including an HTML body — which by definition did not come from here,
  since every route answers JSON and `_unhandled` turns even a crash into JSON. The user
  looked where the message said and found nothing. **An HTML body is the tell**, so that
  now picks the explanation: it names the status, quotes the page's `<title>` or the
  server it identifies as, says the request never reached Lobotomy, and points at the
  proxy's log — with 504 read timeout / 502 upstream closed / 413 body too large spelled
  out. Principle 4 again, in the UI: a message must name a move that works.
- **Werkzeug's access log never reached the file anyone reads.** It is its own logger and
  was going to stderr. It is the single line that proves a request arrived, so it now gets
  the same `FileHandler`, at INFO, with `propagate = False` so the terminal does not
  double-print. `after_request` logs method, path, status and duration for every non-GET
  and every 4xx/5xx (the 8-second `/inbox/list` poll excluded).

Together those make silence diagnostic: **nothing in the log now means the request never
got here**, which points at the proxy rather than at Flask.

**A scan could not be told from the owner, and it buried the log.** Asked *"im being
probed — are we cool?"* over thirty `GET /admin.php -> 404` lines interleaved with a
running ingest. Cool on that scan — every path is a `.php` file, this is Flask, so no
interpreter is in the request path and probing cannot put one there; `debug=False`, so the
Werkzeug console (the one real RCE in a Flask app) is off; both `send_file` handlers are
`@require_login` and resolve-then-contain; and the fifteen unauthenticated routes are the
login/share flows plus `/api/*`, which all go through `_api_auth()` — **which fails closed**,
answering 501 when no key is set rather than letting `"" == ""` authenticate everyone.

But the log could not say any of that, for two separate reasons.

- **It could not say WHO.** Everything arrives through nginx, so `request.remote_addr` is
  the PROXY on every line — the same `192.168.x.x` for the scan and for the owner loading
  `/reading-list`, which is how you can tell it is the proxy. The real address existed only
  in nginx's log. `_client_ip()` reads `X-Forwarded-For` **only when the immediate peer is
  private or loopback**, because that header is attacker-controlled: reached directly it
  returns the real peer rather than believing it. The **rightmost** entry is the one our
  proxy observed; anything to its left the client supplied and could have invented.
- **And it drowned the thing being asked about.** This project has already had its disk
  filled once by its own log volume, so a line per probe is not a safe default — but
  dropping them silently is worse, because then the next "am I being probed?" has no answer.
  The first is logged in full, the rest counted, a summary per window: **32 probes → 2
  lines.** The discriminator is `request.url_rule is None`, which Flask sets only when
  NOTHING matched; a 404 from a route that exists is a real answer to a real request and
  keeps its own line.

`_api_auth` also compares with `hmac.compare_digest` now — a plain `!=` leaks the key a
character at a time to anyone who can measure the reply, on a route that needs no login.

**THE DISK WAS FULL, and this code filled it.** Long articles would not save; short notes
would. The cause, found in nginx's log after days of looking at the application:

    pwritev() "/var/tmp/nginx/client_body_temp/0000000398" failed
              (28: No space left on device)

nginx spools a request body larger than `client_body_buffer_size` (8–16KB) to disk, so a
full filesystem fails **exactly the long pastes and none of the short ones** — and nothing
reaches the application log, because the request is never forwarded. Size is not the
application's limit: both save routes answer 200 JSON at 15KB, 240KB, 1MB, 2MB and
**7.6MB**, and Flask sets no `MAX_CONTENT_LENGTH`.

What filled it was `lobotomy.access.log` at **1.0GB**, and the requests in it were ours.
`base.html` polled `/chat/status` **every 2 seconds on every page of the site with no
visibility check** — 43,200 requests a day from one tab left open, on wiki pages as much
as the reading list — and `/inbox/list` added 10,800 more at 8s. **The irony is that
`serve.py` already filtered both paths out of werkzeug's access log**, so the volume was
invisible in the one log this project reads while nginx recorded every line of it.

Both pollers now take a cadence rather than a fixed interval: 30s idle, the fast rate only
while a job is running or a Wikify has just been clicked, and **no request at all while the
tab is hidden**. 54,000/day → 5,760 for an idle visible tab, 9.4× (measured, not the "10×"
the first version of the test claimed), and zero in the background. `wiki-lint.py`'s 2s
relink poll is allowed by name: it is created only inside `if (s.running)` and cleared when
the sweep ends, which is the rule rather than an exception to it.

Two things to keep from this:

- **A poller is a log writer.** Every poll is a line in a log somewhere, and the one place
  this project looks is the one place they were filtered out of.
- **`tests/test_polling_backoff.py` asserted the constants existed**, which three mutations
  walked straight through: changing `schedule(busy ? BUSY_MS : IDLE_MS)` to
  `schedule(BUSY_MS)` leaves every constant in place. It now pins the conditional at BOTH
  schedule sites — asserting "somewhere" also failed, because each file schedules twice and
  the start-up call satisfied the regex while the tick path was mutated.

`tools/prune_history.py` reports what `wiki/.history/` costs and prunes it, since
`_snapshot_version` keeps 50 revisions PER PAGE with no aggregate cap and nothing ever
reported the total. It was NOT the culprit here — stated because this entry first claimed
it was — but at ~11,000 pages it is the next thing to fill a disk. Dry run by default;
`--apply` required, because a revision is the only copy of what a page said before a write.
`_warn_low_disk()` logs free space at startup and shouts under 500MB.

**`tools/wiki.py`** — CLI wrapper around the same agent tools. An interactive REPL or one-shot runner; no Flask dependency.

**`tools/config.py`** — reads `config.json`. Use `cfg_get(section, key, default)` throughout. Config is never hardcoded.

**`tools/job_queue.py`** — background job queue used by `serve.py` for async inbox processing.

**`submit(key=…)` makes a job unique while it is waiting or running.** Asked what happens
on a second Wikify click: `submit` minted a fresh `secrets.token_hex(8)` every call, so two
clicks queued two complete agent turns over the same raw file, and the only thing in the way
was `btn.disabled = true` in the browser — **lost on a reload, absent in a second tab, and
reset every time the 30-second poll re-renders the row.** At `max_rpm: 1` the duplicate is a
second ~40-minute run spending a per-day quota to re-derive pages the first run already
wrote, then folding the same source into them again.

A duplicate submit queues nothing and **returns the id of the job already in flight**, so
the caller attaches to it — principle 4 in the UI: clicking twice should show you the run
that is happening, not an error about a thing already underway. The key is
`ingest:<raw filename>`; a plain chat message carries no key and is never deduplicated,
because repeating yourself in a conversation is legitimate.

**The release is the risky half, not the guard** — leak a key and that article can never be
wikified again, which is worse than the duplicate. It happens on every exit path: the
worker's `finally` (after a clean run, a cancel, and a crash), and `drain()`, where the
worker's release never fires because the job never ran. It is deliberately **after**
`on_done`, which is what marks the article wikified — release first and there is a window
where the row still offers Wikify while the key is already free. `_job_keys.pop` is what
makes a double release safe, and it is the only thing that needs to — an added
`_keys[k] == job_id` test looked like belt-and-braces for exactly that and was unreachable,
which `mutate.py` reported as a MISSED guard.

Two call-site consequences. `inbox/process-all` must **advance to the next item** on a
duplicate: that job's `on_done` belongs to the click that started it, so ours never fires
and the batch would stop dead at that item. And `window.wikifying` in `inbox.html` is only
the local half — it stops a double click before the round trip, in a `finally` so the early
`return` on a failed ingest cannot leak it.

**Wikify All never touched the queue, and the batch lived in the browser.** Reported as
*"the wikify all button doesn't seem to tie into the work queue? The number didn't go up in
the q"* — and the number was right. Two independent defects, in the template and in the
route, each sufficient on its own:

- **`wikifyAll()` looped in the BROWSER**: `for (const nm of names) await wikifyItem(nm)`,
  one article at a time, each `await` waiting out a ~40-minute ingest before submitting the
  next. So one job ran, the queue behind it was empty, and `pending` — which
  `JobQueue.status()` reports as `qsize()` and the badge in `base.html` renders as "N
  articles queued" — was **0 for the entire batch**. It never called
  `/inbox/process-all` at all; that route was unreachable from the UI.

  **The badge was the symptom; the real defect is that the browser WAS the batch.** Close
  the tab, follow a link, or let the laptop sleep after article three of thirty, and the
  remaining twenty-seven were never submitted, with nothing anywhere recording that they
  were meant to be.
- **And `/inbox/process-all` was chained the same way**, server-side: `_submit_item` queued
  item 0 and only item 0, submitting the next from that job's `on_done` — then **answered
  `{"queued": len(unprocessed)}`**, claiming to have queued thirty articles having queued
  one. The chain bought nothing, because the queue has a single worker and N queued jobs run
  in the same order as N chained ones. What it cost: the backlog was invisible; a
  **cancelled** job killed the rest of the batch, since `_worker` calls `on_done` only
  `if on_done and not cancelled`; and `_batch_running` was cleared at the END of the chain,
  so one cancel left it True forever and every later click answered `409 A batch is already
  running` until the server was restarted.

`_batch_running` is **gone rather than fixed**. The per-item dedupe key already prevents
double submission — a second click finds every item in flight and queues nothing — so the
flag was a second mechanism answering a question `submit(key=…)` had already settled, with
a failure mode of its own. A second click now reports what is already running instead of
refusing, the same choice `submit` makes.

The split that remains is deliberate: **`wikifyItem` is what a single row's button does**
and still streams that job's tool calls live, because watching one ingest is useful and
watching thirty is not. Per-row progress during a batch arrives through the existing poll,
which calls `markRowWikified` as each one lands.

One trap in the rewrite, avoided deliberately: thirty closures built in one loop need their
per-item values bound as **defaults** (`def _setup(_p=inbox_path_str, …)`). Late binding
would hand every job the LAST article's session, which nothing would report — you would
find it by reading the pages the ingest wrote.

**Whether an article is being ingested is the SERVER's answer** (`JobQueue.in_flight`,
`list_inbox`'s `ingest` field). Asked *"will clear queue remove those?"* about a batch the
new Wikify All had just queued. It does — `drain()` drops every waiting job, releases its
dedupe key and leaves the running one to finish — **and the reading list then went on
saying "Queued" for all of them until a page reload.**

That was a regression from the commit before: Wikify All now disables every row it queues,
so where one stale row had been possible there were thirty. But looking at it found two
older faults of the same shape, and all three have one cause — **the browser was inferring
in-flight state from what it had itself started:**

- **Clear Queue left every row disabled** against a server that had released the keys and
  would have taken every one of them again.
- **A reload mid-batch showed every queued row as ready to Wikify.** Nothing was
  double-ingested, because the dedupe key refused the click — but the page was wrong about
  thirty articles and invited a click that did nothing visible.
- **Nothing said WHICH article was being written.** The badge gave a count and the nav went
  busy; the row in flight looked like the other twenty-nine.

`_keys` has held the answer since the dedupe guard was added and nothing could ask for it.
`in_flight()` returns `{key: "running"|"queued"}`, `list_inbox` asks **once per listing**
rather than once per item (the rule the source-page map here learned the hard way, on a
path polled every 8 seconds), and every item carries `ingest: "" | "queued" | "running"` —
so a page load, a poll and a drain cannot disagree. A queue that cannot answer costs the
column and never the page.

**The asymmetry is the part worth remembering.** Every other branch of `patchItemStatus`
patches a one-way transition — content arrives, a page becomes wikified, neither ever goes
back — so the function's shape quietly assumed state only moves forwards. In-flight state
moves both ways, and **the direction nobody wrote is the one a drain needs.** When adding a
field to that function, ask what clears it.

**The queue was in-memory only, and nothing said so** (`_save_pending`, `resume_pending`,
`serve._resume_ingest`). Reported as *"reloading or navigating away resets the reading list
so I can't see what's in the ingest queue / wrong data is displayed."* Reloading the PAGE
was already fixed by the entry above; what was left explains the same symptom and is worse.
**Queue thirty articles, restart the server — a deploy IS a restart — and all thirty were
gone.** The articles stayed in the reading list, so nothing was lost permanently, but ~20
hours of queued work at `max_rpm: 1` silently became nothing and the list then correctly
showed every one as idle, which reads exactly like the display being wrong. `_recover`'s own
docstring says "the work itself is not lost either way" — true of the article, false of the
queue.

Three decisions:

- **Only the KEYS are persisted.** An ingest's messages are derivable: the key is
  `ingest:<raw filename>` and `serve._ingest_job` rebuilds the history, setup and `on_done`
  from that file. Writing the messages would store every queued article's full text plus
  the orientation message, then replay a prompt built against a wiki that has moved on.
  That construction was **hoisted out of the route** so a resumed job and a freshly queued
  one cannot be built two different ways — the resume path is the one nobody watches.
- **Only the WAITING ones, never the one that was running.** If that article is what killed
  the server, re-queueing it is a crash loop that survives restarts. It is in the reading
  list and one click re-runs it. A resume builder may also DECLINE — the article may have
  been wikified or deleted while the server was down — and the mirror is cleared **before**
  any attempt, so one that cannot be built is not retried on every restart forever.
- **A chat turn is never recorded.** No key, messages derivable from nothing, and an
  interactive turn whose browser has gone is not worth resuming.

**The bug this found was in the mirroring, and only a REAL queue showed it.** Two threads
write that file — the submitting thread records a job joining, the WORKER records one
leaving — and the first version shared one `pending.tmp`. Both wrote it, both called
`replace`, the loser got `ENOENT`, and the file that survived was two interleaved writes
(`["ingest:c.md"] "ingest:c.md"]`) which `_load_pending` then refused as malformed. **So a
restart silently resumed nothing — the exact failure the feature exists to prevent.** With
a single-threaded fake it looked perfect. The save now holds the lock and uses a
pid-and-thread temp name.

**`/queue` is the page for it** (`JobQueue.listing`, `drop`, `queue.html`), asked for in the
same message: *"maybe a way to view and manage the queue is needed."* Until then the only
thing that reported the queue at all was the count in the badge — and a count cannot say
which article is in flight, which are behind it, or let you drop one without dropping all
of them. The badge's label is now the link to it, so the thing that tells you there is a
queue is the way into it.

`listing()` reads the Queue's deque under its mutex, because there is no non-destructive
public way to look at a `queue.Queue` — getting that wrong would EAT the batch, which is
what its test exists for. `drop(job_id)` removes one waiting job and **releases its key**,
for the reason `drain` does: a dropped job never runs, so the worker's release never fires,
and a leaked key makes that article permanently un-wikifiable. It refuses to touch the
RUNNING job, which makes dropping always safe — cancelling is the separate, louder call,
and its confirm says what it costs (a part-written article, pages already changed left in
place, the source not marked wikified so a re-run folds the whole thing in again).

**A dead worker looks exactly like a busy one** (`_worker`'s outer guard, `_abandon`).
Reported from a screenshot: **"6 articles queued"** in the badge, the chat not busy, and
every article in the list already finished. Those three cannot all be true of a healthy
queue — between jobs the worker takes the next one immediately, so "jobs waiting, nothing
running" is a sub-millisecond window and not a state you can photograph.

`_worker`'s `while True` had **no outer `try`**. The inner one covered
`stream_agent_turn`; everything around it did not — the tuple unpack, the lock block,
`_save_pending`, `setup()`'s own error path, `_cleanup`, `task_done`. One unexpected
exception in any of them ended the thread, and **nothing says so**: `submit` keeps
accepting work, `status()` keeps counting it, the badge keeps rendering a number, and not
one job runs again until a restart. **The queue looks busy precisely because it is dead.**

That is this file's oldest shape once more — the chromium launcher whose breakage made 65
tests SKIP, the module dropped from discovery, the zero-match mutation pattern: **the
defect and its own symptom are the same thing.** So the recovery is loud, `log.exception`
with the traceback rather than a quiet `continue`; a crash here is still a bug to find,
what must not happen is the queue dying with it.

What `_abandon` has to do is fixed by what a crash leaves behind, and each omission has
its own failure: clear the running marker, or `status()` reports a job in flight for ever
and every row the browser disabled stays disabled; release the dedupe key, or that article
can never be wikified again (`drain` and `drop` release theirs for exactly this reason);
terminate the event stream, or a browser tailing it waits out the idle timeout rather than
being told anything. **`task_done` moved into a `finally`** — skipped, `join()` waits on
that job for ever. And every step inside `_abandon` is wrapped on its own, because it runs
*because* something already failed: a second failure there would propagate out and kill
the thread the handler exists to save.

**`test_mutation_anchors` earned its keep in milliseconds.** Wrapping the loop indented
its body by four, which broke two unrelated anchors (`wikify: a finished job releases its
key`, `queue: the RUNNING job is not re-queued on restart`) — guards that would have gone
unverified until somebody ran the full mutation suite to the end. *An anchor is a
dependency on a spelling, and indentation is a spelling.*

**Not yet known to be the cause of the report**, and that is stated rather than implied:
the screenshot is consistent with a dead worker and also with a stale badge in a tab that
had been hidden, and only `/queue` or the log distinguishes them. This was fixed because
the hole is real and produces exactly that state, not because it was proven to be this
one.

**Clearing the queue reported the user's own instruction as a failure.** Observed after
pressing Clear Queue:

    Error: Queue cleared before this job started — the article is still in the reading list.
    Ingest failed — no wiki page was created. Check errors above.

*"thats not an error, its what i said."* The text is accurate about the mechanism and
wrong in register, and its last clause sends you hunting for a problem that does not
exist — **principle 4 in the UI, failing from the other direction: a message must name a
move that works, and "check errors above" names none when the error above is your own
button press.**

**The report named one of three, and reading it found the other two.**
`{"type": "cancelled"}` was ALREADY emitted by both agent loops when a RUNNING job is
cancelled, and already read by the worker to decide whether to call `on_done` — and
**neither template handled it**, so a cancel fell through to the identical "Ingest failed"
line. So the fix uses a vocabulary that existed rather than adding to it:

| stop | was | now |
|---|---|---|
| Clear Queue (`drain`) | `error` | `cancelled` |
| Drop one job (`drop`) | `error` | `cancelled` |
| Cancel the running job | `cancelled`, ignored by both renderers | rendered |

Three things it had to get right. **Both renderers, always** — `inbox.html` and
`reader.html` tail the same stream and each has its own copy of the event loop, so a type
handled in one and not the other reports a stop as a failure on whichever page you were
looking at. **The flag, not just the notice**: rendering a neutral line and leaving
`Ingest failed` unconditional underneath it looks correct and changes nothing, so the
test requires `cancelledFlag` inside the not-ingested branch rather than merely present in
the file. And **a default for missing `content`**, because `agent.py` yields a bare
`{"type": "cancelled"}` with no message and a renderer interpolating it prints
`undefined`.

Colour follows the reading list's own rule — red is destructive, green is a state, so a
stop the user asked for is **neither**, and `.prog-note` is grey.

Three fixture faults in one run, all the ordinary kind and worth naming because they are
the commonest way an hour goes: `parked_job_queue` takes a directory and is not a context
manager, and **`submit` returns `(job_id, is_duplicate)`** — the test used the tuple as an
id, so the event file it looked for never existed. The regex one is better: the
not-ingested branch grew explanatory comments, so a window anchored 400 characters from
`btn.disabled` stopped spanning it, and the test failed with the message written for
exactly that — *"this test has stopped reaching the code it names"*.

**Three test modules were each duplicating `JobQueue.__init__`'s attribute list**, so the
two attributes this added broke all of them at once — fourteen errors in one run, none
about the thing being tested. `harness.parked_job_queue` is the one fixture now.

### Module state — read this before writing a test or a maintenance pass

`agent.py` keeps mutable state in three places, and code that ignores any of them will
appear to work while doing nothing:

- **Module globals** `REPO_ROOT`, `WIKI_DIR`, `RAW_DIR`, `HISTORY_DIR`. Never capture these
  as default argument values — a `def f(root=WIKI_DIR)` default binds at import, so every
  caller that omits it scans whatever `WIKI_DIR` pointed at *then*. `wiki_pages()` had this
  bug and silently scanned the real wiki under test. Resolve at call time.
- **A thread-local session context** (`_ctx()`, reset by `init_session()`): which pages
  this session has read, how much of each, which sections, which are stale, refusal
  counters. Guards depend on it, and it persists across calls on the same thread.
- **Autolinker caches**: `_title_map_cache`, `_title_regex_cache`, `_title_tokens_cache`,
  `_no_autolink_titles`. Keyed by title, not by wiki.

### The autolinker (common bug surface)

**`tools/agent.py:_autolink()`** — **the only way wiki links are ever created.** The LLM
never writes markdown links; `LOBOTOMY.md` tells it not to, and `_strip_broken_wiki_links`
removes what it writes anyway. It runs in three places: `_autolink_now(p)` after every
write tool, `_post_process_session()` over every touched page at `done()`, and
`relink.py`/`relink_all()` as the whole-wiki catch-up sweep.

Uses a combined regex where group 1 protects existing links and group 2 matches titles bare or with a sub-span already linked (via `_title_alts()`). When a partial match is found (e.g. `CASA of [Monterey County](url)`), the inner link is stripped and the whole phrase is replaced with the longer-title link.

**A title links once per section's prose, and on every list or table row.** This is
Wikipedia's MOS:REPEATLINK, which links once per article but relinks in infoboxes, tables,
captions, footnotes and lists — a reader arrives at those out of order. Two departures from
the letter of it, both forced by the shape of these pages:

- **Per section, not per page.** `donald-trump.md` is 136KB across twenty-odd sections; one
  link at the top leaves the rest with no navigation. A section here is about what an
  article is there. `_seen` resets on every heading line.
- **A lookup row never spends the section's prose mention** (`_is_lookup_row`). A source
  page's `## Entities` / `## Concepts` and a `## Timeline` are lookup tables, and a row
  whose link was spent in a paragraph above it is a dead row. **Not every bullet is one:**
  `## Claims` is a list of full sentences — prose that happens to carry hyphens, read top
  to bottom — and always-linking there put California in all nine claims. Length is the
  honest discriminator between a name and a sentence (60 chars, links flattened first);
  table rows and Timeline bullets are exempted explicitly, since a dated entry is a lookup
  row however long it runs.

**The once-per-section budget belongs to the PAGE, not to the name.** It was a fresh
`_seen` cell per title, and every alias is its own entry in the title map — so
`donald-trump.md` got one first mention as "Donald Trump" and another as "Trump", and a
real paragraph came out carrying both:

    President [Donald Trump](../entities/donald-trump.md)'s brand is deteriorating.
    Anderson contends that [Trump](../entities/donald-trump.md) and the party ...

Two links to one page in one section's prose, which is the repetition the rule exists to
stop; a reader does not care which of a page's names was used. The record is now keyed by
`(target page, section ordinal)` and shared across every pass. That fixes the unlinking
half for free: a repeat already on disk is met by the pass for the name it was written
under — the alias's own pass, whose token test matches it — and that pass now sees the
mention as spent, so it strips the link. The golden corpus had the bug recorded as correct
(`aliases` linked all three of PG&E / Pacific Gas and Electric Company / the utility in one
sentence); that case now expects one link, and `aliases_one_per_section` was added to keep
proving the aliases still MATCH, which one link no longer shows. Longest-first means the
fuller name takes the mention — **but if the alias appears earlier in the section than the
full name, the link lands on the later, fuller mention rather than the first one.**
Wikipedia links the first; fixing that means walking a section by position rather than by
title, which is a different loop.

The half that is easy to miss: the rule must also **unlink** repeats already on disk, or it
applies only to newly written text while ~9,000 pages keep every repeat. Unlinking is
scoped to links the autolinker itself would have written — same target page *and* display
text whose `\w+` tokens are exactly the title's — so a hand-written
`[the disease](../concepts/measles.md)` alias and every external link survive.

Two consequences worth holding on to. **Substitutions now remove link syntax as well as
adding it**, which breaks the old invariant that nothing could expose text for a later
title to match; the result stays deterministic only because `_build_title_map()` is sorted,
so that ordering is now load-bearing for output, not just for convergence. And **group 1
matches every existing link on the line for every candidate title**, so anything expensive
in that branch runs a million times on a large page: parsing the link with a regex there
cost 19× (1.1s → 20.9s on a 63KB page with 1,200 links) until a plain `basename not in`
substring test was put in front of it.

**A shorter title already linked inside a longer one gets its own pass.** Observed on a
source page's `## Entities` list: `[New York University](…) Langone Health`, with
`nyu-langone-health.md` sitting right there. The title map is sorted longest-first, so
when both pages exist the long title wins and this cannot happen — the failure needs a
*sequence*, which is the normal shape of an ingest: the short page exists, the list is
linked, and the long page is created twenty rounds later.

Nothing could then fix it, because group 1 wins at every position. An upgrade is only
reachable when the phrase has bare words BEFORE the linked part — in
`CASA of [Monterey County](url)` group 2 starts matching at "CASA", ahead of the `[`, so
it wins; when the linked span *starts* the phrase, group 1 matches there and returns it
unchanged, and group 2 is never tried. `_title_upgrade_re()` therefore runs the
already-linked forms alone, ahead of the combined regex. It matches **the title's words in
order with link syntax allowed around any of them**, not `_title_alts`'s single contiguous
linked sub-span, because the common shape has several:
`[Planned Parenthood](…) of [California](…)`, produced when a source page lists an entity
before its page exists. Making every piece of link syntax optional means the pattern also
matches bare text, so the replacer declines a match containing no `](` and leaves it to
group 2. **And it rejects a match whose `](` has no `[` of its own inside it** — without
that balance check the shorter title "Monterey County" matches the tail of
`[CASA of Monterey County](…)` and rewrites it to `[CASA of [Monterey County](…)](…)`,
manufacturing the very malformed shape `_LINK_G1` exists to contain. A pass that repairs
nesting must not be able to create it; the golden corpus caught that within the hour. Safe unprotected, because
every alternative carries the title's literal words *and* markdown link syntax: it cannot
match bare prose, and cannot match inside an unrelated link's display text.

Two traps in it. It must **not** touch `_seen` — the combined pass runs over the same line
next, meets the link the upgrade just wrote at group 1, and accounts for the mention
there; marking it in the upgrade made the combined pass read its own new link as a repeat
and unlink it, which the golden corpus caught as three cases losing their links entirely.
And it costs a regex per candidate title per line, so it is gated on `"](" in line` plus a
lowercase substring probe for the title's longest word, kept in step via `lines_lower`
(1.7× → 1.3× on a worst case where every line carries links).

**Group 1's link pattern tolerates one level of brackets in the display text**
(`_LINK_G1`), and that is load-bearing, not cosmetic. The plain `\[[^\]]*\]\([^)]*\)`
mis-parses a malformed `[[a](b)](c)`: it consumes `[[a](b)` and leaves `](c)` behind, so
the scanner meets that path as ordinary text, links the title inside it, and the link
gains a layer — **every pass, forever**. That is the engine that took one page to
twenty-eight layers of nesting, each layer being the previous one wrapped again:

    X0   = ../sources/backgammon-wikipedia.md
    Xk+1 = ../sources/[backgammon](Xk)-[wikipedia](../concepts/wikipedia.md).md

Two independent protections cover it now — `_BARE_PATH` stops a path being linked into at
all, and this stops group 1 handing an interior back to group 2 — and each was verified
with the other disabled. Whatever writes the malformed link in the first place (still
unknown), it can no longer compound. Recovery is a different matter: every layer appends a
real `-wikipedia.md`, so unwinding leaves those behind and **no pass can know they were
fabricated**. `_heal_mangled` recovers the innermost path, which is the most that is
knowable; the rest is a human edit. It takes the FIRST path match, not the last — every
outer `../sources/` is followed by `[`, so only the innermost matches a path pattern at
all, and taking the last returns a different page entirely.

The critical invariant: **never match inside existing markdown links — or inside a bare
URL**. Group 1 of the combined regex takes priority at each position, consuming both before
group 2 can fire. Heading lines are skipped entirely (`is_heading`), so a link inside a
heading was written by hand, not by this.

Bare URLs (`_BARE_URL`) were missing from group 1 for a long time, and the golden baseline
had the result recorded as correct: `https://example.com/meta/page` became
`https://example.com/[meta](../entities/meta.md)/page`. Two failures at once — the URL no
longer resolves, and the link points at a page the sentence was not about, because "meta"
there is a path segment. Prevention alone was not enough to fix it: group 1 protects
complete links, so a link already inside a URL is shielded by the very mechanism meant to
stop it. `_MANGLED_URL_RE` therefore unwraps them at the top of `_autolink`, before
anything else reads the text, and the wiki heals on the next write or relink with no
separate pass.

**A relative path is the same hazard without a scheme, and far commoner** — every page's
own links look like one, so prose that names a file gets mangled. `_BARE_PATH` covers
`../sources/foo.md`, `sources/foo.md` and a bare `foo.md`. Observed:
`Adapted from ../sources/backgammon-wikipedia.md` became
`../sources/[backgammon](…)-[wikipedia](…).md` — which **renders as an ordinary sentence
with two plausible links**, so it reads fine on the page and only `/wiki/lint` ever
notices. Do not conclude from a clean-looking page that link syntax is intact.

**Code is not prose, and none of it was protected** (`_CODE_SPAN`, `is_fenced`,
`_unlink_in_code`). Reported from a live page: `` `container.exe` `` came out as
`` `[container](../concepts/container.md).exe` ``, because a page titled "Container"
existed and `\b` is satisfied by the dot. `_BARE_PATH` covers `.md` only, and the general
rule it is a special case of was missing. Reproducing it showed the inline case was the
mild one — a fenced ```` ```sh ```` block came out as
`[docker](…) run --rm [python](…):3`, and **the reader copies that line into a terminal**.
`<code>` and `<pre>` too, since `render_md` passes HTML through.

Fenced blocks are line-ranged like `is_heading`; a fence closes only on a run of its OWN
character at least as long, or a `~~~` inside a ```` ``` ```` block would resume linking
mid-block. A `#` inside a fence is a shell comment, so it is cleared from `is_heading` —
it was advancing the section ordinal and resetting the once-per-section budget mid-section.

**Prevention alone freezes the damage** — the `_MANGLED_URL_RE` lesson exactly: once a link
is inside a span, group 1 protects it, so the mechanism that stops new ones is what keeps
the old ones forever. `_unlink_in_code` runs at the top of `_autolink`, scoped to links the
autolinker itself would have written (relative, ending `.md`), so a page documenting
markdown keeps `` `[label](https://example.com)` `` exactly as written.

Two traps. A span opened with N backticks closes on a run of N and may CONTAIN shorter
runs, so ``` ``docker ` ps`` ``` is one span — the first pattern used `` `[^`\n]*` `` for
every length, the two-tick span never matched, and **the golden corpus recorded the link
inside it as correct**, which is the baseline-enshrines-the-bug trap the corpus exists to
catch. And the alternation sits inside group 1 of the combined regex, so it must stay
capture-free or the title group renumbers; that is why the lengths are written out rather
than matched with a backreference.

**Known gap, stated rather than half-handled:** a 4-space *indented* code block is not
protected. Telling one from a lazy continuation under a bullet needs list state, and
getting that wrong would silently stop linking inside ordinary nested lists — a worse
failure than the one it fixes.

`repair_links._repair_nested` used to make this permanent. When it could recover no target
from inside the mangled URL it truncated at the first `[`, turning
`[Backgammon](../sources/[backgammon].md)` into `[Backgammon](../sources)` — a link to a
**directory**, which resolves, so lint fell silent while the real target was gone for good.
It now leaves what it cannot repair alone: visible damage that keeps getting reported beats
an invented link that hides it, and the dangling pass or `_MANGLED_URL_RE` handles the
shape properly on the next run.

Performance: the title+alias map and the per-title compiled regexes are cached in memory (`_title_map_cache`, `_title_regex_cache`). `_atomic_write` invalidates them only when a write actually changes `title`/`aliases`/`no_autolink`; an mtime-scan backstop in `_build_title_map()` catches writes that bypass `_atomic_write` (other processes, manual edits), with per-file vetted mtimes so the backstop doesn't false-fire on the autolinker's own body-only writes. This invalidation logic has been a repeat bug source — change it with care and test all of: safe write keeps cache, title change invalidates, bypass write is detected, safe write doesn't mask a concurrent bypass.

A per-title token prefilter (`_title_tokens_cache`) skips any title whose words are not all
present in the page — at ~9,000 titles this is what keeps a single autolink under a second.
**A per-LINE probe does the same job one level down**, and matters more since the repeat
rule landed: the body prefilter only says a title appears *somewhere*, so without it the
combined regex runs over every line for every candidate title. Profiling a 119KB page
against 9,600 titles showed **731,390 calls into the replacer**, and that one substring
test took 13.8s to 9.4s. The probe is the longest `\w+` **token**, not the longest
whitespace-word, because `noah's` is never found in a line spelling it `noah’s` — it would
reject the line before the flexible pattern could match.

**Ninety seconds to add seven links, and the prefilter stops helping exactly when it
matters** (`lines_tokens`). Reported as a save that would not finish:

    16:42:27  built title map with 19964 entries
    16:43:56  autolink: linked 7 title(s) in wiki/entities/us-department-of-justice.md
              (89.9s, 19960 titles checked)
    16:43:56  POST /api/wiki/entities/us-department-of-justice.md/save -> 200 in 90051ms  << SLOW

**The save itself was never in doubt** — `wiki_save` writes before it links, deliberately,
so the text was on disk at 16:42:27 and the remaining 89 seconds bought seven links. Worth
saying plainly to whoever reports this next: an edit that seems not to save has already
saved.

**The benchmark was wrong before it was right, for the fourth time in this file, and the
way it was wrong IS the finding.** A 20,000-title fixture ran in **0.25s** — because its
synthetic titles each ended in a unique number ("John Smith 1234"), so the body prefilter
rejected 20,000 of 20,000 and the hot loop never ran. Rebuilt with titles and prose drawn
from ONE vocabulary it took **203s warm**. So the driver is not the title count, it is
**how many titles survive the prefilter**, and a wiki about one subject is the worst case
by construction: 20,000 pages about American politics all carry "department", "justice",
"united", "states", so a page about the Justice Department defeats the filter wholesale.
A fixture whose titles and prose do not overlap measures nothing. Measured:

    titles surviving the body prefilter:  17,696 of 20,000  (88%)
    (title, line) pairs:                   5,308,800
    admitted by the longest-token probe:   2,194,141  (41.3%)   gate cost 2.06s
    admitted by all-tokens-in-line:          282,632  ( 5.3%)   gate cost 0.40s
    regex invocations avoided:              1,911,509  (87.1%)

End to end on that fixture (141KB page, 20,000 titles, 100% surviving the body prefilter):

    warm autolink   203s -> 29.3s     6.9x
    cold autolink   750s -> 624s      1.2x

**The safety argument is one sentence: a title match cannot span a line break.** So "every
`\w+` token of the title appears in THIS line" is a valid necessary condition — the
identical argument the body prefilter already rests on, applied per line — and the subset
test is *5× cheaper* than the substring probe it supplements, because scanning a
400-character line for a word costs more than a frozenset lookup. Built once per page, for
the reason `lines_lower` is: per title it would be O(titles × lines) again, which is the
cost being removed.

Four things about it:

- **The loop order is untouched, and that is the whole reason this is a performance change
  rather than a behavioural one.** Inverting to lines-outer with a token→titles index is
  the textbook fix and it would change the OUTPUT: the once-per-section record is shared
  across titles, so processing title A over every line before title B is what decides
  which of two names for one page takes a section's single mention. This file already
  records that the sorted title map is load-bearing for output and not merely for
  convergence; that is the line being respected.
- **`lines_tokens[i]` must be kept in step at both substitution sites**, like
  `lines_lower[i]`. A substitution removes link syntax as well as adding it, so the token
  set genuinely changes. The direction happens to be forgiving — a stale set is a superset,
  which admits more rather than less — but relying on that is exactly the fragility to
  avoid, and the failure would be a missing link on precisely the lines that already got
  one.
- **Built from the FOLDED, lowered line.** From the raw line a title probing for `peter`
  is rejected on a line spelling the name `Péter`, which is the `noah's` trap and then the
  diacritics trap for a third time — and it fails as a *missing link*, not as an error. The
  mutation for this change pins that, because there is nothing else to pin.
- **It cannot be mutation-tested in the CAUGHT sense, and no mutation pretends otherwise.**
  Deleting the gate makes the autolinker slower and not wrong, so no test can catch its
  removal. This file's rule is "add a mutation whenever you add a guard" — this is a
  prefilter, so what is mutable is its correctness rather than its presence.

`tests/test_autolink_line_gate.py` is the oracle, `test_search_prefilter`'s shape with one
improvement: it uses the **production regex** rather than a transcription, because
`_autolink` leaves every candidate title's compiled pattern in `_title_regex_cache`, so
running it once hands the real thing over. For every (title, line) pair the old gate
admitted and the new one rejects, the regex must produce no change and no title-group
match. It also asserts the fixture still defeats the body prefilter — without that, every
other assertion in the module passes trivially over an empty candidate set, which is
exactly how the first benchmark fooled me.

One case checked because it is the one that could cost links: "U.S. Department of Justice"
tokenizes to `{u, s, department, of, justice}`, so prose writing "US Department of Justice"
fails the new gate. Measured — **today's code does not link that either**, so nothing is
lost. The body prefilter has the same weakness and has always had it.

**The cold run barely moved, and what is left is REGEX COMPILATION — ~17,500 patterns at
~34ms each.** `_title_alts` emits an alternative for every contiguous word sub-span of a
multi-word title, so each pattern is large. `_title_regex_cache` pays this once per title
per PROCESS, so it lands on the first writes after a restart (a deploy is a restart) and
is free afterwards; the warm figure is the one an ordinary save sees.

**Lazy compilation looked obvious, was measured, rejected — and the rejection was right
about the page it was measured on and wrong everywhere else.** The precedent is in this
same function: `_upgrade` is compiled on the first line that could use it, deliberately, so
deferring `combined` the same way looked free. Counted first, on a 141KB page: **17,494 of
17,696 surviving titles (98.9%) pass the per-line gate on at least one line**, so 202
compilations would have been avoided out of 17,696. A single-word title like
"Investigation" passes the gate wherever that word appears, and a single-domain wiki is
full of them. The patch was not written. That number was flagged as fixture-dependent in
the optimistic direction, and it is a floor on the saving rather than a verdict.

**It was generalised from one page size to all of them, and that is the whole defect**
(`_build_title_regex`). Reported as a curation client finding *"every call now times out,
including read-only dry runs on small pages"*, with the log naming the cost precisely:

    autolink: no changes in wiki/entities/putin.md (132.6s, 22173 titles)
    api_mcp_write entities/putin.md: 1788 -> 189 chars
    POST /api/mcp/write -> 200 in 133163ms  << SLOW

**One hundred and thirty-two seconds to link a 1.8KB page, and find nothing.** The gate's
selectivity is a function of HOW MANY LINES THERE ARE, which the 141KB measurement could
not see: a multi-word title needs all its tokens on ONE line, and a short page has twenty
of them. Measured across three page sizes on one 22,000-title fixture, which reproduces the
98.9% above and so is comparable to the fixture that rejected this:

    page      survivors   reach a line          wasted compiles
    1.7KB        18,889    3,456 ( 18.3%)                15,433
    40KB         22,000   21,727 ( 98.8%)                   273
    141KB        22,000   22,000 (100.0%)                     0

Compilation is superlinear in the name's word count, because `_title_alts` emits an
alternative per contiguous word sub-span: **0.9ms at one word, 17.7ms at four, 38.9ms at
five, 105.8ms at seven** — and the fixed group-1 preamble is 0.3ms of that, so it is all
`_title_alts`. End to end at 8,000 titles against a small page: 6,983 survivors, **1,488
patterns actually compiled, 12.6s against ~140.5s — 11.2×**; at 22,000 titles the cold pass
is 36.8s. A warm pass is unchanged, since the cache is the cache.

**A curation pass is small pages almost exclusively** — emptying a one-word page writes ~200
characters — so the case the rejection did not cover is the one the tier exists for. The
general form, and this file's own trap from the other side: *a measurement is a finding
about the case measured, and generalising it to a case it could not see is how a correct
rejection becomes a wrong one.* The cure is the same as for the fixture traps above — vary
the axis the cost actually depends on, which here was the page, not the title count.

**It cannot be mutation-tested for its PRESENCE**, the same as the per-line gate: reverting
it makes the autolinker slower and not wrong. What is testable is its CORRECTNESS, and
`tests/test_autolink_lazy_compile.py` is the oracle — a lazily-compiled pass must produce
byte-identical output to an eagerly-compiled one, where "eager" is reproduced exactly as the
old loop did it. The saving is asserted by COUNTING compiled patterns, never by timing, for
`test_inbox_listing`'s reason; and the call site is mutated, because this file already
records that a scoped call site can revert with the whole suite still green.

One fixture fault worth keeping, the oldest shape here: the single-title test picked two
words present in the body and checked they never shared the FIRST line, while the gate
checks EVERY line — so the pair co-occurred further down and the assertion ran against a
title that was legitimately compiled. It verifies the pair now instead of assuming it.
*A fixture that cannot reach the code it names proves nothing.* And `assertNotIn` on the
cache printed every compiled pattern, ~50KB of regex, to say one name was present.

**`test_autolink_line_gate.py` had to follow the code**, for the reason its own docstring
now gives: it read the compiled pattern out of `_title_regex_cache`, which held one for
every candidate while compilation was eager. It is empty for precisely the titles whose
lines the gate rejects — which is what that test is about — so it would have skipped every
pair and failed on its own `skipped > 0` guard, saying the fixture had stopped reaching the
code. It calls `_build_title_regex` now, which keeps the stated property that the oracle
uses the production regex rather than a transcription.

**Three mutation anchors went stale in the same change and `test_mutation_anchors` caught
them in 56ms** — all three pinned the `re.compile` block by its text, at sixteen spaces of
indentation, and it moved into a function at twelve. A guard MOVED, not a guard removed,
which is what that module's own entry predicts. *An anchor is a dependency on a spelling,
and indentation is a spelling.*

**No longer open:** `_build_title_map`'s mtime backstop used to cost ~20,000 `stat()` calls
per autolink here, quadratic over a whole-wiki relink. See the backstop entry above — the
scan is 3.5× cheaper and gone entirely inside `title_map_sweep()`.

**A stale-cache rebuild threw away every compiled pattern, and that un-did the lazy
compilation above.** Asked after a `title map cache stale (a wiki page changed outside
_atomic_write)` line appeared with nobody editing the tree — *"does MCP violate? or new
page?"* **Neither**, and both halves were checked rather than assumed: every MCP tool's
data arrives over HTTP through `_atomic_write` (`NoSecondWriterTest` pins it), and the only
`write_text` calls in `serve.py` that skip the chokepoint write files in `raw/`, which the
backstop never scans. A CREATE cannot produce that line either — `_atomic_write` handles it
with `if not _existed: _title_map_cache = None; return`, which invalidates outright and
returns BEFORE the staleness path, so the next build is a plain rebuild that logs nothing.

The line means the cache was live and the scan found a page newer than the watermark and
unvetted. Vetting happens only inside `elif _title_map_cache is not None:`, and a rebuild
sets the cache to `None` and THEN spends ~0.76s reading 20,000 pages — so a write landing
in that window is unvetted by construction, which the code says out loud: *"a write that
lands mid-scan is still caught as stale on the next call."* It fails in the safe direction,
and **`relink.py` makes it routine**, since that runs in its own process and every page it
writes is a bypass write from the server's point of view.

**So the message is benign and the COST was not.** The rebuild ran
`_title_regex_cache = {}`, on the reasoning that *"any compiled regex keyed by a title that
was renamed or removed would otherwise linger forever"* — which is a MEMORY argument, not a
correctness one, because lookups only ever happen for titles in the current map. Both
caches are pure functions of the title STRING: the pattern is `_title_alts(title)` plus
module constants, the tokens are the title's folded `\w+` words. Nothing a rebuild changes
can make an entry for a surviving title wrong. Measured on a 6,000-title single-vocabulary
fixture, autolinking a fully-warm page immediately after a rebuild:

    patterns KEPT       0.23s
    patterns CLEARED   18.60s      80x

So one stale-cache rebuild cost an otherwise-warm page its cold figure again — at 22,174
titles and with compilation superlinear in word count, that is a floor. **Pruning answers
the original concern exactly**: the caches are filtered to the surviving title set after
the map is built, so a rename or a merge cannot grow them without bound, and every title
that still exists keeps its pattern.

**`_no_autolink_titles` must still be cleared, and that is the half to get wrong.** It is
read from each page's frontmatter — wiki STATE, not a function of the title — so a page
that loses `no_autolink: true` has to be picked up; retaining it would silently keep that
page unlinkable for ever. `_vetted_mtimes` stays cleared too, superseded by the fresh
watermark. Given this file's standing warning that the invalidation logic "has been a
repeat bug source", both directions of the flag are pinned by a test, and the mutation for
it is `_no_autolink_titles or set()`.

**Retention's PRESENCE cannot be mutation-tested**, the third guard in a row with that
property: clearing the caches makes the autolinker slower and not wrong.
`tests/test_title_cache_retention.py` pins the correctness instead — a kept pattern must
produce byte-identical output to a fresh one, a renamed title loses its old pattern, an
alias is pruned with its page — and asserts the saving by **counting `_title_alts` calls,
never by timing**. The two catchable halves, the prune and the frontmatter-derived set,
each have a mutation.

**And the benchmark was wrong before it was right for the FIFTH time in this file, in the
exact way this file already documents.** The first fixture gave every synthetic title a
unique `X<i>` suffix, so all 6,000 failed the body prefilter, the hot loop never ran, and
it reported **0 patterns compiled and a 0.07s cold autolink** — a number that looks like
success and measures nothing. Titles and prose have to come from ONE vocabulary. *A
measurement whose fixture cannot reach the code it names is not a measurement.*

**A comma in a title is optional in the text** (`_FLEX_CHARS[","]`), and the failure it
fixes is a WRONG link rather than a missing one. A wiki holding "University of California"
beside "University of California, Merced" linked prose saying *University of California
Merced* (no comma) to the parent: the long title did not match, so the shorter one did, and
a sentence about the campus pointed at the whole system. The link resolves, so lint is
silent and the page reads fine.

**Only that direction is safe.** A space in a title must NOT match a comma in the text, or
"attended by Smith, Johnson and Lee" links two people as one. A title carries the
punctuation of a formal name; prose carries the punctuation of a sentence, and only one of
those is safe to relax. Measured first: with both pages present and spelled alike, the
comma was never the problem — longest-first already gave each campus its own link.

Two limits that remain, stated so they are not mistaken for bugs: prose saying "UC Merced"
still needs an `aliases:` entry, and a campus with no page of its own
("University of California, Santa Cruz" where only the parent exists) links the parent and
stops mid-name — declining that needs the linker to know ", Santa Cruz" continues a proper
name, and "Monterey County, California" is the same shape with the opposite right answer.

**Typographic variants are the same character for matching** (`_esc_flex`). An article
writes "Noah’s Ark Scans" with a curly apostrophe, the page is created as "Noah's Ark
Scans" with a straight one, and the autolinker — matching the title literally — silently
skipped it while every other name in the same list linked. `_resolve_page` already
normalised, so no duplicate page was created and nothing reported it. Apostrophes, quotes
and dashes each match their whole family; the display text keeps whatever the page wrote,
since rewriting an author's punctuation is not the linker's job.

**An accented letter and its base are the same letter for matching** (`_fold_diacritics`,
`_FLEX_FAMILIES`, `_FOLD_EXTRA`). Reported as *"ingest wanted Peter but page is Péter
Magyar. I added the alias, but maybe there's a better way?"* There is: an alias is the wrong
tool twice over — it has to be added by hand for every accented name in a growing wiki, and
`aliases:` is documented as a human override for a name the page does **not** carry, while
"Peter Magyar" is the same name with the accent dropped the way prose drops it.

**The accent was being DELETED rather than folded, and that was not in the report.**
Measured before changing anything: `_norm_name_key('Péter Magyar')` → `p ter magyar`, and
`_slug_for` → `p-ter-magyar`. `é` is not in `[a-z0-9]`, so it became a **separator** and one
name turned into two words. So the resolver was not merely missing a match, it was comparing
a mangled string — three consequences, all closed: a duplicate page waiting to be created
(`_resolve_page` answered NO PAGE for a page sitting right there), a prose mention that
never linked, and a filename with a hole in it that nobody would type.

`_FLEX_FAMILIES` is **generated, not listed**: every Latin codepoint whose NFKD
decomposition is one ASCII base letter joins that base's character class, so one table
covers é è ê ë ē ė ę ě and the next alphabet with no code change. Letters carrying no
combining mark need their own table — NFKD leaves ø, ł, đ, ß, æ and þ untouched, so a fold
built on NFKD alone silently misses every Scandinavian and Polish name. The multi-letter
folds go **one direction only** (a title's ß may be written "ss"; a title's "ss" must not
match ß, or "Essen" matches "Eßen"), the same asymmetry the comma rule has.

**The prefilters are what make or break it, and the first version of this change failed
there — silently.** `_autolink` skips a title whose `\w+` tokens are not all in the body,
then skips each line that does not contain the title's longest token, and both compare
literally: a title probing for `péter` finds nothing in a line spelling the name `Peter`, so
the line is rejected **before** the flexible pattern can match and the whole fix does
nothing. The regex matched and no link appeared. That trap is already written down for
`noah's` against `noah’s`; this is the same trap one alphabet along, and both sides are
folded now — `lines_lower`, `body_tokens`, the cached per-title tokens, the unlink test's
display-text comparison, and the two places `lines_lower` is refreshed in place. **Folded
strings are used only for substring and set tests, never for positions**, because folding
can change a string's length (ß→ss) and an offset into it would not map back.

The cost is ~0 on an accented page and under 7% on an ASCII one, after two fixes. A
`s.isascii()` early return, since plain ASCII cannot hold an accent — this runs per line and
per candidate title, so NFKD would otherwise be paid hundreds of thousands of times on a
large page. And the per-line probe is now **derived** from the cached folded token set
(`max(needed, key=len)`) rather than folding the title again: it is the longest of those
tokens by construction, and recomputing it was ~10% of a whole-page autolink by itself.
**The benchmark was wrong before it was right**, for the third time in this file: the first
run reported a 45% folding penalty on a page with no accents in it, which is impossible for
a short-circuited fold — the first timed run was paying the per-title regex compilation for
1,500 titles. Warm the caches before timing anything.

**And it surfaced a latent bug worth its own name, because it has nothing to do with
accents: two names for one page unlinked each other and left NOTHING.** The pass that writes
a link marks the section's mention spent; a later pass for another name of the same page then
meets that link at group 1, reads "mention already spent", and strips it as a repeat. It
needs two names whose `\w+` tokens are **equal**, which an alias rarely is — "Lancet" vs
"The Lancet", "PG&E" vs "PG and E" all differ — so it sat there unseen. Folding made
"Péter Magyar" and "Peter Magyar" exactly that, and the reported fix produced a page with no
link where there had been one.

The answer is the upgrade pass's, which already documents this hazard three screens down: a
link this run just wrote is accounted for by the NEXT pass's group-1 encounter rather than
counted twice. `_created_at` holds `(page, line)` for a link this run created, and the
group-1 branch keeps such a link instead of stripping it — **spending the credit**, so a
genuine repeat further along the line still loses its link. Credits are **staged** in
`_new_credits` and merged only once the line's substitution finishes, because within one
pass a bare mention linked early in a line and a pre-existing link later in it really are
two mentions and the second must still be stripped.

**`_slug_for` folding has a compatibility edge, and it is covered rather than assumed.**
Pages created before this are on disk as `p-ter-magyar.md`, so the filename fallback in
`_resolve_page` no longer matches them — the folded title key has to carry it, which it
does. Those filenames are left alone: renaming is `rename_page.py`'s job, it rewrites every
inbound link, and a startup sweep that renamed files would be a different and much louder
kind of change.

**The repeat-link rule is not free.** The same fixture runs 4.5s on the code before it and
9.9s after, because group 1 now inspects every existing link rather than returning it
untouched. That is the cost of unlinking repeats, and it is paid on every write to a large
page; the probe above is what keeps it from being 3×.

**A title that is also a common word bleeds, and the once-per-section rule makes that
worse than a stray link.** A page titled "Lost" links *lost* in "the hikers were lost for
three days"; "Agency", "Power" and "Mission" do the same. Matching is case-insensitive
(`re.IGNORECASE` on the combined regex), so there is no way for the linker to tell the
proper noun from the common one. Measured, after renaming the page to "Lost (TV series)"
and adding `aliases: ["Lost"]` to win the links back:

    The hikers were [lost](../entities/lost-tv-series.md) for three days,
    and the finale of Lost aired in 2010.

The alias took the ADJECTIVE, and that **spent the section's one mention**, so the genuine
subject went unlinked. An alias is strictly worse than no alias here. Until matching can be
case-sensitive for such a name, the honest settings are a disambiguated title (the
parenthetical never appears in prose, so the bleeding stops and `rename_page.py` strips the
wrong links back to plain text) plus `no_autolink: true`, which declares the intent and
keeps the page in `lookup_titles` so an ingest cannot create a duplicate later.

`tools/bleeding_titles.py` finds them, and needs no dictionary because **the wiki reports on
itself**: a proper noun is written capitalised wherever it appears and a common noun
lowercase, so counting both per title says which is which. It separates links already on
disk (damage done) from bare lowercase occurrences (what the next relink will link), and the
capitalised count over-counts sentence-initial use, which makes it conservative. Its whole
value is in not crying wolf — "Nvidia" and "Gavin Newsom" must never appear in the report —
so that is what its mutations protect.

`_build_title_map()` must be **deterministic**. It was not once (unsorted glob, no sort
tiebreak) and the resulting map order changed the output, so `relink` never converged: two
consecutive whole-wiki runs both reported hundreds of changes.

`merge_page()` has the same problem in miniature and solves it locally: `_claims`
compares the two bodies line by line, so two pages for one hospital each describing it by
their own title looked like two different sentences, and the merge was refused — blocking
the cleanup the naming mismatch had made necessary. Running the merge *is* the judgement
that these are one subject, so within that call every name either page has (titles and
aliases, longest first, word-bounded) folds to one placeholder before comparing. Note the
guard that is *not* there: a minimum name length looks like protection against folding
"NY" inside "company" and is not one, because the fold runs over both pages and mangles
them identically — `\b` is the real guard, and no mutation could catch the length cutoff
being removed.

**That line-by-line comparison was also losing text, silently, and `--carry` is what found
it.** Asked *"can you make merges easier? editing deltas by hand is a real pain"*, over a
`find_duplicate_pages.py` run showing **35 groups, 73 pages**. Everything in a merge was
mechanical except one step — it refuses while the loser still says anything the survivor
does not, prints those lines, and leaves you to move them — and across 35 groups that one
step is the whole cost of the cleanup.

Making the report usable meant reporting the delta rather than the paragraph holding it: a
claim is a LINE, a section's prose is one line per paragraph, so an Overview repeating the
survivor's first sentence and adding one clause came back whole and had to be diffed by
eye. Splitting it into sentences to report it exposed the bug. **The old test asked whether
either line contained the other** — so a loser paragraph that repeated the survivor's and
then APPENDED a sentence satisfied `survivor_line in loser_line`, counted as already-said,
and the merge went through and deleted the page with that sentence in it. No `--force`, no
refusal, nothing in the output. The one shape where a page genuinely extends another is the
one shape that was dropped, and the symmetric test that caused it looks obviously correct.
Comparison is per sentence now; a line the splitter cannot divide still gets the symmetric
test, because a one-sentence paragraph merely reflowed is not new material and treating it
as such would make every merge refuse.

`--carry` then appends each non-summary line to the survivor's section of the same name.
Three things it had to get right:

- **A summary delta is carried and MARKED, and refusing it was the wrong call.** The first
  version refused, on the grounds that appending to an `## Overview` is precisely the
  accretion `_accreted_dated_sentences` refuses and `overview_drift.py` reports on 11,000
  pages. That reasoning is sound about the accretion and was wrong about the cost: across
  28 duplicate groups it meant 28 separate summary rewrites, **each one blocking the merge
  behind it**, which is exactly the hand work `--carry` exists to remove — *"could you just
  carry into the overview / definition so I don't have to do this one at a time. Mark the
  page with TODO or something, but just do it?"*

  **The marker is the whole difference.** What the write guards refuse is a summary growing
  by a sentence per ingest with **nothing recording that it happened** — the page then reads
  as though somebody wrote it that way, and only a drift report ever notices. A carried
  summary gets a visible `**TODO — merged from <page>, fold into the summary above:**` line
  AND `todo: "merge: summary needs rewriting"` in frontmatter, so it is a declared,
  listable, temporary state: `grep -rl '^todo:' wiki/entities wiki/concepts`. Both halves
  are needed and each has its own mutation — a marker only a grep can see is one nobody
  acts on, and a marker only a reader can see cannot be listed. A clean merge is **not**
  flagged, or the listing is every page ever merged and says nothing.

  The generalisable part: **a guard against silent drift is not a guard against drift that
  announces itself.** Where the objection is "this will be forgotten", a marker answers it
  and a refusal just moves the work. `--strict-summary` keeps the refusal for anyone who
  would rather do it page by page.
- **A differently-named section is created and REPORTED, not mapped.** The first version of
  this claimed it would land `## Political Stances` in the survivor's `## Positions`, and
  said so in its docstring and its test. It cannot: deciding those two headings name one
  subject is a judgement, not a string comparison, and a tool that guessed would merge a
  section about policy into one about appointments. So it does what `append_section` does —
  create it and say so — because creating a section is legitimate and a refusal would have
  no escape hatch.
- **The refusal has to name the SURVIVOR's summary section.** Reported from a live run a
  day after this shipped, merging `concepts/war-in-iran.md` and `concepts/iran-war.md` into
  `entities/us-iran-war.md`: the refusal said `update_section(section='Definition')`, which
  is the LOSERS' heading, because they are concept pages. The survivor is an entity, so its
  summary is `## Overview` — following that instruction is either refused for a section
  that does not exist or, through `append_section`, puts a `## Definition` onto an entity
  page. **Principle 4's documented worst case, shipped**: a refusal that renames one
  violation into another. Nineteen tests passed over it, because every one of them merged an
  entity into an entity, so the two headings were the same word. `_survivor_summary` reads
  the survivor's own heading where it has one and falls back to `_OPENER` for its type,
  naming `append_section` rather than `update_section` when the section is not there yet.
- **A carried list has to stay a list, and that took three fixes.** From the same run. The
  losers' `## Contradictions` is `- **Claim**: …` followed by its indented `Status:` line.
  `"\n\n".join` looked obviously right and made three one-item lists out of one structure;
  joining tightly was not enough, because the carry used the sentence-filtered text and
  every sentence had been `.strip()`ed, so `  Status:` arrived with no indent and stopped
  being a continuation whatever it was joined with. A line with nothing dropped is carried
  **verbatim** now, and a partial carry keeps its own leading marker. The general lesson:
  **a tool that rebuilds a line from its parts has to put the markup back, and markdown's
  markup is whitespace.**
- **And `_fold` was not stripping the list marker.** `_claims` strips a line's marker before
  comparing, so a survivor bullet is stored as bare prose — while a loser *sentence* kept
  its `- `, never matched anything, and the bullet was carried whole. **Every list item
  whose first sentence the survivor already had was duplicated on merge.** Found by a test
  written for the indent fix, which is the second time this week a bug surfaced from a test
  aimed at something else.
- **The carried text has to reach disk on the refusing path.** `_merge_page_impl` writes the
  survivor once, near the bottom, after the aliases and sources are folded in — and a
  summary delta `return`s before that point, so a carry was computed, reported in
  `result["carried"]`, and dropped. **Every unit test passed**, because they all asserted on
  the result dict or on a merge that succeeded; running the real CLI against an
  AIPAC-shaped fixture showed two sections missing from the file. The lesson is the one this
  file keeps relearning: a test that reads the return value is not a test that the write
  happened.

**`_resolve_page()` is the one place that decides create-vs-update**, and `lookup_titles`,
`done()`'s listed-name check and the duplicate guards all share it. That sharing is a
feature — they cannot contradict each other — and it is also why a gap in it produces a
duplicate page rather than a stray round: every caller is wrong the same way at once.
Observed: an ingest listed "New York University Langone Health", created the page as
"NYU Langone Health", and then `done()` demanded the page, `lookup_titles` confirmed the
demand ("this answer is exact… do not double-check it"), and the model wrote a second page
for the same hospital. `_initialism_match()` closes that: it **declares** a match, unlike
`_norm_title_key()` which only suggests one, because every word outside the initialism has
to match exactly and both names must be consumed completely. A run of at least two
consecutive words is required, which keeps it off ordinary abbreviation — "MS Word" does
not match "Microsoft Word". A first-letter prefilter keeps the extra scan free: whether the
first words are the same word or one initialises the other, they share a first letter.

**A leading national qualifier is the same subject** (`_jurisdiction_match`,
`_JURISDICTION_PREFIXES`), and the duplicate it produced was made by the LAST call of an
ingest: the run updated `entities/commission-of-fine-arts.md` early on and twenty rounds
later created `entities/u-s-commission-of-fine-arts.md`. `_initialism_match` cannot see it —
`U.S.` is not an initialism OF anything in the other name, it is a word added in front of
it — so every check answered NO PAGE, and `find_duplicate_pages.py` will not report the
pair either, because the two titles have different keys. It runs as a **separate loop**
from the initialism one, which is gated on a shared first letter: sound for an initialism
and wrong here by construction, since the qualifier is what changes the first letter.

**The ≥2-word remainder is the whole guard.** "US Steel" is not "Steel", "US Open" is not
"Open", "U.S. Bank" is not "Bank"; at two words and up the shape is an institution's name
and the qualifier is a formality prose adds and drops freely. **"federal" and "national"
are deliberately not in the list**, and the asymmetry is why: a false match here does not
create a duplicate page, it sends the write to the WRONG page. "U.S." is a place and never
part of what a body does, while "National" and "Federal" sit inside formal names whose
remainder is often a subject of its own — a "National Gallery" is not a "Gallery". The
observed pair was geographic, so the list is geographic; add one when a real pair is
observed, not because it looks similar.

**And `create_file` had no title-level duplicate check at all** — only the path. That is
the call that actually wrote the second page: `lookup_titles` and `done()`'s worklist both
share `_resolve_page` and both would now route this name to UPDATE, but neither is on the
write path, so nothing stood between the model and the file. It refuses on the resolver
now, which is safe because `_resolve_page` only ever **declares** a match (exact title or
alias, the page's own slug, a spelled-out initialism, a leading qualifier) — the same
answer `lookup_titles` gives for that name in that session, so the refusal cannot
contradict the routing the model was handed.

**A dated page and its general one are both correct, and nothing told the model both
existed** (`_undated_title`, `_dated_note`, `by_undated`). Reported after a curation client
split one from the other: *"The cleaner just moved a ton of stuff from midterm elections to
2026 midterm elections. One is the concept, the other is what happened. If I ingest another
article about 2026 midterm election results and fallout, will it go back to the general
page? Is this fixable mechanically? I suspect not."*

**Measured before anything was written, and the answer is yes it would, and yes it is —
partly.** The split itself is sound and stable: `_resolve_page` sends each exact name to its
own page, and `duplicate_page_groups` does not group the pair, both deliberately, so nothing
will ever propose merging them back. What was missing is the one reply that stands where the
decision is made:

    - Midterm Elections → wiki/concepts/midterm-elections.md ... sections: Definition
    ...
    This answer is exact and covers aliases — do not call search_wiki to double-check it.

**It never mentions the dated page, and then forbids looking for it.** That closing clause
is why the omission is worse than silence — an ingest whose entity list says "Midterm
Elections" puts the 2026 results back on the concept page, and the reply it was working from
told it there was nothing else to find.

So the hint goes on the ROW, which is where the model picks a destination, and it is a
**report rather than a refusal**: which of the two a paragraph belongs to is a judgement
about the material, so there is no move to name and a guard would have no escape hatch
(principle 4). `append_section`'s duplicate-name note has that shape for that reason. Both
directions, because both arrive, and on CREATE rows as well as UPDATE ones — a name with no
page of its own is the likelier case, since the model is about to call `create_file` and a
dated sibling is the reason not to.

**`_undated_title` is a THIRD key and deliberately not folded into `_norm_title_key`**, for
`_singular_title_key`'s reason: that key also steers create-vs-update, and declaring
"2026 Midterm Elections" and "Midterm Elections" the same name is precisely the merge this
exists to prevent. A year at the FRONT or the BACK is the instance marker; a year in the
MIDDLE belongs to the name ("Treaty of 1818 Boundary Commission"), and the remainder must
still carry a letter, or a bare "2026" reduces to the empty key and matches every untitled
thing. Built in the same pass that builds `by_norm`, because it runs over every title in the
wiki and the one loop is free.

**The known false shape is stated rather than guarded against:** "Windows 2000" undates to
"Windows", so a wiki holding both would see a hint. It only ever surfaces when both pages
exist, it is a note and not a refusal, and inventing a rule to suppress it is how a report
starts crying wolf about the real ones.

**The stated GAP is what the other half of this change answers.** A VARIANT name —
"2026 Midterms", "2026 Midterm Election Results" — resolves to no page at all and gets no
hint, because relating it to the dated page needs stemming that would cry wolf. That is
what `aliases:` has always been for, and `set_page_fields` is what made it settable; the
two were built together and `tests/test_set_page_fields.py` pins the pair working, with the
general page REFUSED the dated name by the collision guard.

Pages can carry an `aliases:` frontmatter list (e.g. `aliases: ["gonzales", "uc davis"]`) for common short names that the autolinker should also match. The LLM is not instructed to set this field — it's a manual human override for when the formal page title differs from how the subject is typically referenced in prose. `no_autolink: true` excludes a page from *linking* but deliberately keeps it in the title map, because hiding it from `lookup_titles` made the agent create duplicate pages.

### Write-path guards

The densest logic in the file, and the reason the wiki survives an LLM editing it. Five
tools write pages — `create_file`, `update_file`, `update_section`, `append_section`,
`replace_text` — and each runs the same structural checks through shared helpers
(`_heading_dupes`, `_bad_headings`, `_absorb_date_qualifiers`) so they cannot disagree
about what is legal.

Three principles, each learned expensively:

1. **Absorb what is unambiguous; refuse only what needs a decision.** A refusal costs a
   full round trip (observed: 44 messages, 270KB, ~60s) and the model has to be able to act
   on it. An entity page opening with `## Definition` is one heading with the wrong name —
   renamed silently. `## Fiscal Challenges (2026)` is a standing heading with a date bolted
   on — the date is dropped. `## 2026 Outbreak` is NOT that: the date is the subject's own
   name, so there is nothing to strip, and it is accepted (see the date-rule reversal
   below).
2. **On update paths, check the delta, not the page.** Only violations the edit
   *introduces* are refused. An earlier duplicate-heading guard checked the whole resulting
   page and deadlocked 176 real pages: the only edits that could have fixed them were the
   ones it refused.
3. **A refusal names every problem, not the first one found.** `create_file` collects
   them and returns one numbered list. A call can be wrong in several independent ways at
   once, and each refusal costs a full round: an observed ingest spent three refusals and
   three minutes on one page, told about its missing `## Overview`, then — after fixing
   that — told it needed a source page first, which had been true from the start and said
   nothing about the body. Only the checks that make the rest meaningless return early:
   no path, outside `wiki/`, bad filename, page already exists (that reply carries the
   content), missing title or type.
4. **A refusal must name a move that works — the call, not the constraint.** The
   recurring failure here is a guard that is locally correct about its own question but
   answers a question the caller cannot act on — `lookup_titles` right that no title
   matched, `create_file` right that the path existed. Worst case: renaming one violation
   into another, so the refusal quotes a heading the model never wrote.
   The subtler version costs data rather than rounds. `update_section`'s duplicate-heading
   refusal used to end "Send the section's body only": true, and silent about where the
   material for that other section should go. An observed ingest resent the identical call
   twice, then complied by deleting the heading and leaving a second section's content
   inside `## Overview`. A guard that names no destination does not prevent the damage, it
   redirects it somewhere quieter. That refusal now names the call — `update_section(path,
   section='<the other one>', content=…)`, or `append_section` to create one — and says
   the text is not wasted. Where a refusal names a call, a test should follow its
   instructions and assert they succeed; that is the only version of the assertion that
   proves anything.

Also enforced: search limited to 2 per term per session; `done()` refused if an ingest
wrote no entity/concept pages or never established a source page; `update_file` refused
until the session has read the page's full content, and `update_section` until it has read
that section; all-lowercase titles refused — and, on a source page, a majority-lowercase
`## Entities` / `## Concepts` list, since each row becomes a page title in Step 5 and the
page is immutable afterwards, so it is permanent; the check is on the ratio because
"bell hooks" is a real name and a per-row rule would leave no way to write it;
`wiki/log.md` and `wiki/index.md` refused;
`wiki/sources/` pages immutable after creation.

**`done()` derives `ingested` rather than asking for it.** `serve.py`'s `on_done` marks
the reading-list article wikified only on `__ingested__:1`, and that flag used to be an
optional boolean the model had to remember twenty-odd rounds after the work — with nothing
in the reply to say it was forgotten, and the only consequence on a page the model never
sees. A 23-round ingest that updated fourteen pages and created its source page reported
`__AGENT_DONE__:0` and left the article unwikified; every round of it was served by the
fallback model, which is the variation that turns "usually remembers" into "did not".
`done()` already knows — there is an inbox path and a source page, and the refusals above
guarantee both — so it derives, keeps the argument as a backstop, and an explicit `true`
still wins. A raw file with `fetch_failed` still reports `0`, because no source page was
created for it and there is nothing to derive from. Same shape as `ensure_h1`.

**The template is a guess about the name, not a description of the page.** The model
reaches `update_section(path, "Overview")` without reading anything, because
`LOBOTOMY.md`'s entity template guarantees an `## Overview` and that guess is right nearly
always. The danger is the belief that comes with it. A page updated for a year grows
headings the template never mentions, and the failure was an **asymmetry**: a guess that
MISSES already got the full section list from the not-found reply and self-corrected,
while a guess that HITS got that one section and nothing else — so material belonging
under "Sanctions and the Oil Sector" was merged into Overview with nothing to notice. The
hit is the common case, so the quiet failure was the common one. Both replies now name the
page's other sections (names only; the body is already in the reply).

`append_section` had the same cause and a worse result: asked for the template's
"Positions" on a page calling it "Political Stances", it created a second section for one
subject and reported success — `_heading_dupes` cannot see that, because the *names*
differ. That one **reports rather than refuses**, because creating a section is legitimate
and a refusal would have no escape hatch: there is no "yes, really" argument, so the model
would loop or give up (principle 4).

**A summary section is rewritten, never appended to** (`_accreted_dated_sentences`,
`_summary_accretion_refusal`). Reported by showing a live `florida.md` and asking *"does
this read like an Overview to you?"*:

    Florida is a U.S. state located in the southeastern region. In August 2026, housing
    market data showed typical home values at $375,470… In 2026, amid nationwide
    redistricting battles… As of October 2026, the state is also battling a significant
    dengue outbreak… In October 2026, state officials announced that Florida would
    discontinue the use of Flock Safety…

Measured: one paragraph, seven sentences, 1,723 characters, 18 links — and **only the first
sentence is about Florida.** The other six are six different articles, each appended by the
ingest that read it, four opening with a date.

**Nothing was malformed and no guard fired.** Every individual write was a small, legal
addition to a section that permits additions. This is the exact mirror of the shrink guard
— which refuses a section that CONDENSES — and that guard's own comment already named this
failure as "the pile the wiki is not supposed to become". Growing by a sentence at a time
was never checked. It is also not a formatting problem: reflowing it into paragraphs gives
five tidy paragraphs about housing, redistricting, primaries, dengue and surveillance, none
of which is an overview of Florida.

Two conditions, and both are needed or the check is useless or a nuisance. **The old text
must survive verbatim** — the accretion signature, since a genuine revision rewrites the
summary to account for the new material. And **the added text must open a sentence with a
date**, which is what separates a news item from a summary line. It deliberately does NOT
fire on a sentence that merely contains a year ("The 2026 primary season saw…"); the value
of a check like this is in not crying wolf, the `bleeding_titles` lesson. Compared with
links flattened and whitespace collapsed, because the page is autolinked and the agent
writes plain text, so a byte comparison reports "changed" for a sentence nobody touched.

Both write paths go through the one helper — guard `update_section` alone and the damage
simply arrives via `append_section`, where appending to a summary is accretion by
construction. Scoped to the ADDED text only, so a page that is already a pile stays
editable and the write that repairs it is the one to make (principle 2; an earlier
whole-page heading guard deadlocked 176 pages by forgetting this).

The refusal names four moves, because which one fits depends on something only the model
knows: a new named section, `add_timeline_entry`, a page of its own, or the summary resent
rewritten. It quotes the offending sentences, since a refusal that names the text it is
objecting to is one the model can act on.

**Its first live ingest found two defects in that refusal, both in one log.** The agent met
it on `pete-ricketts.md` and **resent the identical call twice more** — three refusals for
one sentence, ~60s of pacing each. Four named moves were not enough on their own, because
nothing in the reply CHANGED between attempts, and a model reading a refusal as "that did
not go through" tries again. A per-`(page, section)` counter on the session context now
escalates: the second and later refusals say outright that this exact call has already been
refused, and **drop the menu** for the one call that always works. A menu is what it just
failed to act on.

And option 1 **steered it into another guard** — told to name a section for the subject it
chose `'2026 Senate Campaign'`, which the date-in-heading rule then refused, costing another
round. That is principle 4's documented worst case, renaming one violation into another, and
here it was near-certain rather than unlucky: this material is dated by definition, so the
obvious name carries its year. The lesson generalises — **a refusal that tells the model to
write something new has to respect the rules the OTHER guards will apply to it.**

**The first fix was to warn the model off a dated name, and the better one was to delete the
rule** (`_NAMED_EVENT_HEADING_RE`, `_new_section_budget`). Asked *"Why wouldn't 2026 Midterm
Elections be a valid topic, and I know 'Midterm Elections' aren't better. What problem are we
trying to solve with the date stuff and is there a better way to go about that?"* — and both
halves of that are right.

**Counted against the eleven sections that prompted the rule, the date test catches three:**
one dated, two with "Recent". The other eight — Leadership, Legal Challenges, Political
Treatment ×2, Election Reporting, Political Advertising Role, State Legislative Initiatives,
Contemporary Political Proposals — have perfectly ordinary names and sailed through. So it
missed the majority of the thing it existed for **and** refused names that are correct: a
politician's page is structured exactly as "## 2026 Senate Campaign", and the undated name
cannot hold two campaigns, so the refusal made the pile MORE likely. The rule's own
justification said a section "is revised in place for ever" — true of "## Recent
Developments", and false of a heading naming one bounded event, which is correct for ever
*because* it carries the year.

The seam is POSITION, which the absorber already used: a trailing `(2026)` is a qualifier
bolted onto a standing topic and is dropped; a **leading** year is part of a proper name and
is kept. A bare `## 2026` is not a name, so a word after the year is required.

**What replaces it measures the count, because the count was always the defect**
(`_NEW_SECTIONS_PER_PAGE = 2`). Two new sections on one page in one session is an article
that genuinely opened a subject the page lacked; the **third is refused**, and the second
says so in the reply, where it is cheap and arrives just as the model decides where the next
paragraph goes. Scoped per page per session: a page legitimately grows sections over its
life and two articles each adding one is how that should happen, so what is wrong is one
article turning one page into a changelog of headings.

It **refuses** rather than reporting, which `append_section`'s duplicate-name note
deliberately does not — and the difference is principle 4. The duplicate-name case cannot
name a move, because deciding that "Political Stances" and "Positions" are one subject is a
judgement; here the alternatives are concrete and already exist (an existing section, a
timeline entry, a page of the event's own), and the budget being per PAGE means the escape
hatch of last resort is a different page, which is usually the right answer anyway.

**A broad source still gets its many headings, and the reason is structural rather than a
carve-out.** Asked *"if I ingest a wikipedia page on a new topic, one would expect a bunch
of headers because it is a broad article; does that work in the new paradigm?"* It does: the
budget lives in `append_section`'s new-section branch, and a broad article's headings do not
arrive one `append_section` at a time. A new page is born whole from one `create_file` call,
and a thin existing page is restructured with `update_file`. **What is counted is headings
bolted onto an existing page one call at a time**, which is the shape of a changelog and not
the shape of an article. `tests/test_section_budget.py`'s `ABroadArticleTest` pins all three
paths, because they live in different functions and nothing else said out loud that only one
of them is charged.

The count is spent only once a write LANDS. Charging it at the check would spend the budget
on a call the heading rules went on to refuse, so a model correcting a heading name would
find the budget gone for a section it never created.

**Three consequences had to be chased, and the third is the one worth copying.** Both
accretion refusals told the model a section name must carry no date — now wrong advice, and
advice that steers toward the worse name, so both were rewritten. `LOBOTOMY.md`'s rule 3 was
split into the qualifier half and the new budget. And **sixteen tests failed**, of which
three asserted the old behaviour and were rewritten to record the reversal rather than
deleted (`test_leading_date_refused` became
`test_a_leading_date_is_a_NAMED_EVENT_and_is_allowed`; `DatedHeadingTrapTest`'s proof the
trap existed became the proof it is gone) — a suite still demanding a refusal the code no
longer makes is worse than no assertion.

One fixture fault fell out, and it is a shape to watch: `test_heading_rules`' create loop
builds every case with the title "Widgets", and it only avoided a duplicate-title refusal
because the dated case failed before writing anything. **A subTest that starts succeeding
where its predecessor used to fail is how shared fixture state surfaces.**

**Then a whole ingest was measured and the menu turned out to be ranked backwards.** Asked
*"happy with this run?"* over a production log; counted: **82 tool calls, 36 refused
(44%)** — 20 read-before-write, 8 summary accretion, 3 shrink, 2 page-exists — 39 pages
touched, 11 refused twice or more, and **11 NEW sections created on existing pages** from
one article: Leadership, Legal Challenges, Political Treatment ×2, Election Reporting,
Political Advertising Role, State Legislative Initiatives, Recent Developments,
Contemporary Political Proposals, Recent Controversies, 2026 Midterms Context.

Option 1 was *"a standing feature of the subject → append_section"*, and it is the cheapest
of the four moves to take: no date to extract, no judgement about whether the event is a
subject, no rewrite of existing prose. So it was taken reflexively, and **a page with a
section per news item is the same pile this guard exists to prevent, in a different
shape** — a heading per headline instead of a sentence per headline. The menu is ordered
timeline → page of its own → rewrite the summary → new section, with the last marked as a
last resort and the eleven named out loud; LOBOTOMY.md section 5 lost its *"the answer is a
new section, not Overview"* line for the same reason, and the test asserting that wording
was replaced rather than deleted so the reversal is on the record.

**And three of those eleven headings were changelogs, which nothing refused**
(`_RECENCY_HEADING_RE`). "Recent Developments", "Recent Controversies" — the dated-heading
mistake with the date left implicit, and **implicit is worse**: "## 2026 Senate Campaign"
at least records which year it froze at, while "## Recent Developments" claims to be
current forever, nothing revises it, and the next ingest adds its own news underneath. The
argument for refusing a dated heading applies word for word.

**A recency qualifier is required, and a bare noun is never refused.** `## Controversies`
is a legitimate standing section on a person's page and `## Events` on a festival's;
refusing those would be the crying-wolf failure every report here is built around. It is
the "Recent"/"Latest"/"Current"/"Ongoing" in front of the noun that makes the changelog,
and a mutation that loosens `match` to `search` is what keeps that honest. The date rule
wins where both match ("Recent 2026 Developments"), because it is the more specific finding
and its refusal is the one that explains the rename — so the order inside `_bad_headings`
is load-bearing. Both accretion refusals name this rule too, since a model told to name a
section for dated material reaches for exactly this heading: principle 4's worst case again,
one violation renamed into another.

**And the read-before-write refusal says outright that the draft was written blind.** It
was 20 of the 82 calls, with 11 pages refused twice or more — the handback removed the
round trip and did nothing about what the model does with the text, and a model reading a
refusal as "that did not go through" resends the same draft. Both branches now say, before
the payload, that the draft was composed without the page in front of it and that
**resending it unchanged is the one response that wastes what it is being handed** — REVISE
on the whole-page branch, MERGE on the section one. Placement is asserted: a model that
stops reading at the handed-back text never reaches an instruction underneath it.

**The guard decides WHERE material goes; it says nothing about what deserves recording,
and the first thing it steered produced an under-recorded page.** The same ingest put a
224-character paragraph on `los-angeles.md` and a 222-character one on `san-diego.md`,
because a president had said on the record that enemies should be allowed to destroy both
cities. This entry first called that "a passing rhetorical mention" and asked whether it
should have touched those pages at all. **That was wrong, and wrong in a way worth naming:
it inferred the importance of an event from the number of bytes the model wrote about it.**
The raw file was `trump-on-war-in-iran-let-em-take-out-los-angeles-let-em-take.md` — the
remark was not mentioned in the article, it WAS the article.

The real defect is the inverse. The source page's `## Entities` list named Donald Trump,
Los Angeles, San Diego and Iran — **the participants, and not the story** — so the account
of what happened had nowhere to live and was split into a sentence per participant. The
guard was right that it did not belong in Overview; option 3 (a page of its own) was the
right move and the model did not take it, because every example the refusal and the schema
gave was a SLOW-BURNING event — an outbreak, an election, a trial, an investigation — so a
single day's remark read as not qualifying.

**A page is the only thing this wiki can link**, and that is the mechanical argument rather
than an editorial one: the autolinker matches page titles, so a subject with a page is
linked from every page that mentions it in every future ingest, forever, while a subject
with only a section is remembered in the one place somebody happened to put it. "Findable
everywhere it is relevant" is precisely what a page buys and a section cannot. LOBOTOMY.md
Step 3 now says the event itself belongs on the entity list beside the people and places in
it, the event template covers a single incident as well as an unfolding one, and option 3
names the discriminator the model actually needed: **is this page the subject of what
happened, or a participant in it?**

One trap closed with it: a model freshly refused for the dated HEADING `## 2026 Senate
Campaign` will over-generalize and decline to name the event at all, so the schema says
outright that a page TITLE may carry a date — "2026 Irkutsk Plague Outbreak" is fine. **That
asymmetry is gone now that a leading-date HEADING is accepted too**, and the trap with it;
the entry is kept because the over-generalisation it describes is what a blanket refusal
does to a model, whatever the rule is about.

**The sentence splitter was the fiddly part.** "U.S. Senate" split in two and the fragment
then opened with a capital, so no heuristic about the FOLLOWING text could repair it — the
test has to be on what precedes the dot. A fixed-width two-character lookbehind rejects a
dot preceded by a single capital (U.S., J.D.), and a short abbreviation list covers
"Sen."/"Dr."/"Aug.", where the dot follows a lowercase letter.

`tools/overview_drift.py` is the other half, for the ~11,400 pages already written: the
guard stops the wiki acquiring more, and nothing else could say how many already have it.
It reads, never writes, and **offers no repair on purpose** — where a dated sentence
belongs is a judgement about what the page is for.

**`tools/page_report.py` is the whole-page version of that question.** Asked *"if I gave
you the text of the current donald-trump.md page, what could you do with it? It's pretty
much a complete mess."* — 223,659 bytes, fourteen sections, 53.8s to autolink against
13,195 titles. **The mess was nine separate defects**, and most of them are counting
problems no human can do by eye at that size: five empty sections (three of them with
sources for their subject in the page's own frontmatter, so ingested text was missing);
two parallel dumping grounds holding the same pile in prose and in bullets, saying the Lake
Ontario renaming six times and the Sept 29 AI accord in four separate bullets; and one
sentence verbatim twice. Report-only, no LLM, no `--apply`, for `overview_drift.py`'s
reason.

Three of its checks are worth naming here because each one is a filter rather than a
finding, and the filter is the hard part:

- **A `PILE` needs size AND dated news.** Size alone reports the section that is working —
  a page's principal section is supposed to be its biggest. Dated openers alone report the
  Timeline of every event page in the wiki.
- **The duplicate comparison must see through the autolinking, and must use containment.**
  Two copies of one paragraph are reliably linked DIFFERENTLY, because the once-per-section
  budget is keyed on `(target page, section ordinal)` — so a byte comparison finds nothing
  on a real page. And the common shape is a short bullet wholly absorbed into a long
  paragraph, which Jaccard scores low exactly when it matters; the short one being fully
  contained IS the finding. A bullet's bold label (`- **AI**: …`) comes off first, or the
  commonest duplicate shape there is — one sentence written once as prose and once as a
  labelled bullet — matches nothing.
- **A split proper name (`White [House](…)`) is only reported when the FULLER name is a
  page the autolinker knows.** Three weaker tests each cried wolf: a capitalised word
  before a capitalised one-word link flags `Trump [Republicans](…)`; adding an honorific
  list fixes `President [Trump](…)` and not that; and a word ending in a dot made
  *"at the White. [House](…) members objected"* into the name "White House", because `.` has
  to be in the word pattern for "U.S." and `_norm_name_key` strips it back out
  (`_ABBREV_TAIL_RE` is agent.py's own answer to that and is shared). Asking whether "White
  House" is itself a title settles it **the autolinker's own way** — the title map is sorted
  longest-first precisely so the longer name wins, which makes every hit a race the linker
  is designed to win and lost, and therefore something `_title_upgrade_re` should be able to
  repair.

**And one thing it deliberately refuses to answer.** Common-word bleeding — `[notes]`,
`[standing]`, `[power]`, dozens of them on that page — is listed and never flagged. A page
titled "Tariffs" is SUPPOSED to be linked from the word `tariffs` and one titled "Notes" is
not, and **nothing on a single page distinguishes them**: the evidence is wiki-wide, which
is what `bleeding_titles.py` reads. Duplicating a worse version of that answer would put
dozens of confident wrong findings in front of the real ones, which is the same
not-crying-wolf constraint every report here is built around.

**Four refusals hand the needed content back in the same response** — `update_section`
(unread section), `update_file` (unread page, and stale page), `create_file` (page
exists) — and handing it back is only half the job. Each must also say
`— do NOT call read_file first` (or `read_section`) and wrap the payload in
`<file path="…">` / `<section path="…" name="…">` delimiters. `update_section` was the one
missing both, and an observed ingest was handed the section text and called `read_section`
for it anyway: a full round, plus one of the inter-round pacing windows, to fetch what it
was already holding. A refusal that leaves the wasteful route open is one the model will
take. `tests/test_handback_refusals.py` asserts the contract across all four at once so
they cannot drift apart again.

**A tag is one string however the model wrapped it** (`norm_tag`, `parse_tags_line`,
`render_tags_line`). Observed: `tags: ["justice-department", `law-enforcement`,
`federal-agency`, "drug-policy"]` — backticks, because the model renders a tag name as
code, and that is not YAML quoting at all. The single bad line was not the bug; the bug is
that it **spread**, and doing so needed four separate places to disagree about what a tag
is. `update_file` passed the model's `tags:` line through verbatim — `type:` is sanitized
three lines away, from the `concept}EX_HEAT_CP` episode, and `tags:` never was — so it
reached disk; `_collect_tags` stripped `"` and `'` but not backticks, so it entered the
wiki's canonical tag list; `orientation_message()` hands that list to every later ingest as
*"Prefer tags from this list"*; the model copied it onto the next page. **One page's
markdown habit became the wiki's vocabulary, and repairing a page by hand could not stop
it** — every other page carrying the tag fed it straight back on the next round. That is
the shape to watch for: a malformed value that is read back as input becomes
self-reinforcing, and the fix has to break the *loop*, not clean the value. All four sites
now go through one canonicalizer, `heal_pages` repairs pages already on disk (one
mechanically-correct answer, so absorbed per principle 1), and `serve.py`'s two tag views
used it too — a backticked tag was splitting one subject's tag page in two. Case is folded
for the same reason, since the schema already says lowercase.

**A leading underscore marks a tag as machinery, not subject matter** (`is_utility_tag`,
`_UTILITY_TAG_PREFIX`, `_TODO_TAG`). Asked for in two steps — *"add a Tag 'todo' for todo
items, so I can dig them out quickly"*, then *"maybe special case '_todo' or other
underscores so we can build some utility for the future"*, which is the better shape: a
namespace, so the next utility tag costs a name and no code. `merge_page --carry` sets
`_todo` on any page whose summary it folded, and `tag:_todo` or `/wiki/tags/_todo` lists
them.

**The trap is the backticked-tag loop exactly.** `_collect_tags` scans every page and
`orientation_message` hands that list to every ingest as *"Prefer tags from this list"* — so
adding `_todo` naively tells the model to prefer it, the model tags unrelated pages with it,
and the one listing the tag exists to produce fills with noise. The filter is therefore in
`orientation_message` and **deliberately not** in `_collect_tags`: the tag pages and
`/wiki/tags/_todo` must still see it, and filtering at the source would have removed the
feature while fixing the bug. A prefix rather than a list, because a list is a second place
to forget. `LOBOTOMY.md` tells the model never to invent, copy or **remove** one — it is
somebody's worklist — and the schema needs that line precisely because the tag is absent
from the vocabulary, so the only way the model meets one is on a page it is already editing.

**A `--carry` merge declared a temporary state that could not be undeclared**
(`set_utility_tag`, `/api/mcp/tag`). Reported by a curation client that had
finished the work and could not record it: *"6 pages still carry the _todo tag even though
their text is clean: Tariffs (51k), Midterm Elections (61k), Trade War (40k), Data Centers
(36k)… On the other 16, I cleared the tag by rewriting the whole page. These six are too
big for that, and the server can only change the tag through a whole-page rewrite."*

**This file's ratchet shape once more, in the metadata.** The marker's whole justification
above is that it is *"a declared, listable, temporary state"* — and temporary means there
is an exit. A 61,000-character page's exit was a 61,000-character write, whose autolink
pass is exactly what `cite_sources` exists to avoid. So the biggest pages, which are
precisely the ones a `--carry` merge lands on, kept the tag for ever, and **the listing the
tag exists to produce filled with pages that were already done** — which makes the feature
worse than useless at the size it was built for.

`cite_sources`' shape exactly: the body is never touched, only the `tags:` line, so the
cost is one read and one write whatever the page's size and nothing is re-linked. Write
tier, by that tier's own test — it touches ONE page and is revertable from that page's
history.

**Utility tags only, and the asymmetry is the design rather than a restriction.** A subject
tag is content — it says what the page is about — so removing one is a page edit and belongs
to `write_page`, the same argument that makes `cite_sources` additive. A utility tag is
machinery: `_UTILITY_TAG_PREFIX` already namespaces it, it is already hidden from
`orientation_message`'s vocabulary, and **it was set by a TOOL rather than written by a
judgement**, so clearing it is that tool's exit. The namespace pays off a second time — the
next utility tag is settable and clearable the day it is named, with no code.

**It shipped able only to CLEAR, and that was an asymmetry with no argument behind it.**
Asked — *"clear_tag seems like a very specific tool, when I would think a general tool
(change_metadata type thing) would be more flexible?"* — and the general tool is
`set_page_fields`, which arrived hours later; the answer to the question as asked was that
a generic setter would be general in name only, since most frontmatter fields must not be
client-set at all (`title` is `rename_page`'s job, `type` is healed from the directory, the
rest are system-managed) and the guard is most of each tool: `cite_sources` refuses a slug
naming no source page, this refuses the body marker, `set_page_fields` refuses a colliding
alias. A tool that dispatched to all three would be the same code behind a description that
could no longer say what refuses what — and that description is the only documentation a
connector gets before its first call.

**What the question was right about is narrower and was real: a client could sign a
worklist off and not open one.** Marking a page to come back to meant the whole-page
rewrite this tool exists to avoid, on exactly the pages where that is impossible. So it
takes a direction, and **the two guards are direction-specific rather than the tool being
two tools**: the marker refusal belongs to clearing, because dropping the tag while the
damage is visible is what makes a page unlistable and *adding* one cannot; and the paired
`todo:` field is dropped on a clear and never written on a set, since its value is a message
`--carry` composed and this tool cannot invent one. The boolean is checked with
`isinstance` rather than truthiness, because `"false"` is a string, is truthy, and would do
the opposite of what whoever sent it asked for — on the one argument that decides which way
the write goes.

**Clearing the tag while the body marker is still there is REFUSED, and that is the guard
worth keeping.** The tag is how these pages are FOUND: drop it with the
`**TODO — merged from …**` line still in the prose and the page becomes unlistable while
still carrying visible damage — strictly worse than the state being fixed. The refusal
quotes the marker and names `replace_passage`, and a test follows it and asserts it
succeeds, which is the only version of that assertion that proves the move is reachable. It
is also what `_CARRY_TODO_RE` was compiled for: that pattern had been defined and used
**nowhere** since it was written.

**And that shipped as HALF a fix, found by asking which other fields have the same shape**
(`_drop_fm_field`). `--carry` writes **two** markers — the `_todo` tag and
`todo: "merge: summary needs rewriting"` — in the same block, and this file's own documented
way to list these pages is `grep -rl '^todo:'`. So clearing the tag alone left every
signed-off page on that list for ever: the same still-listed / unlistable split the
body-marker guard exists to prevent, one field along, and verified on the live
`concepts/tariffs.md`, which carries both. **A state written in two places is cleared in two
places or not at all.**

**Only the carry marker's own value is removed.** A `todo:` somebody wrote by hand says
something this tool cannot read, and deleting a person's note while signing off a tool's is
how a metadata edit loses work — so a different value is KEPT and reported, naming the grep
that will still list the page. And `_drop_fm_field` is scoped to the frontmatter block for
the reason `_set_fm_field` inserts relative to it: a `todo:` in the BODY is prose a page may
legitimately contain.

**The field surface was swept rather than spot-checked, and three more have no exit.**
Measured against every frontmatter field — `title`, `type`, `tags`, `created`, `updated`,
`sources`, `url`, `raw_source`, `aliases`, `no_autolink`, `deprecated`, `todo` — asking
which can be changed without a whole-page rewrite:

    tags        utility tags: set_utility_tag       subject tags: page edit, by design
    sources     cite_sources (additive)              un-citing: page edit, by design
    title       rename_page (curate)                 ok
    type        healed from the directory            ok
    created/updated/url/raw_source                   system-managed, no client need
    todo        FIXED HERE                           was: whole-page rewrite only
    aliases     set_page_fields (curate)             was: merge_page's additive fold only
    no_autolink set_page_fields (curate)             was: nothing wrote it at all
    deprecated  set_page_fields (curate)             was: nothing wrote it at all

**The last three were the same ratchet and are fixed now** (`set_page_fields`,
`SETTABLE_PAGE_FIELDS`, `/api/mcp/curate/fields`). This entry stood as *"stated rather than
fixed here"* for one commit, and what it stated is why they could not stay that way: the
remedies this file already documents run **through** them. A bleeding common-word title's
honest setting is a disambiguated title **plus `no_autolink: true`**, which
`bleeding_titles.py` reports and cannot apply; and a bad alias produces WRONG links rather
than missing ones — the worse failure — which a curation client removed by hand during the
live cleanup. On a page past the practical rewrite size the repair each of those names was
unreachable, which is the same sentence as the `_todo` entry above.

`cite_sources`' shape, for `cite_sources`' reason: the body is never read or written, only
the named frontmatter lines, so the cost is one read and one write whatever the page
weighs and **no link pass runs** — which is what makes it affordable on the 500,000-
character pages these settings are most needed on.

**CURATE tier, by the write tier's own test.** That tier is "touches ONE page and is
revertable from that page's history". Each of these writes is revertable; none of them is
confined to one page. An alias enters `_build_title_map`, so from the next relink every
page in the wiki that writes that name links **here** — the same wiki-wide reach that makes
`rename_page` a curation tool. `no_autolink` withdraws a page from linking everywhere at
once, and `deprecated` retires it from `lookup_titles`, which then refuses both to update it
and to create a replacement.

**A colliding alias is REFUSED, and that is the guard that matters.** The title map is one
namespace and `_build_title_map` is sorted, so a name owned by two pages resolves by
**spelling**: every mention of it would silently link to whichever sorted first. *A missing
alias costs a link; a colliding one moves links off a page that was right.* Another page's
aliases count, not only its titles, because that is the namespace the autolinker actually
resolves. The refusal names both moves — merge them, or write the name out in full —
because which applies is a judgement about the subjects (principle 4), and the page's own
title is **skipped rather than refused**, since the exact lookup already finds it and a
second name only gives the autolinker another way to spend a section's one mention.

**Clearing a flag removes the field rather than writing `false`**, and the last alias takes
the `aliases:` line with it. Every reader of these treats absent and false alike
(`_parse_title_fields` among them), so a line saying nothing is drift for `heal_pages` to
meet later. Idempotent for `normalize_timeline`'s reason: asking for what the page already
says writes nothing, or the field tools would fill page history with empty revisions.

**What it does NOT do is re-link the wiki**, and the result says so rather than implying it:
pages written before the change keep the links they have until their next write or a
whole-wiki relink. Silently doing the relink would put a 42-minute sweep behind a
one-field call.

**The second half of the request was declined, and the reasoning is already on record**:
*"merge_pages folding the loser's summary into the survivor's itself, rather than leaving a
TODO marker."* `merge_page` is pure Python with no LLM, and mechanically appending one
summary to another **is** the accretion `_accreted_dated_sentences` refuses — the entry
above records that refusing the carry outright was the wrong call and that marking it was
the right one, for exactly this reason. The marker is the handoff to a judgement, and what
was missing was not the fold but the sign-off.

**The entity/concept split cannot be trusted, so three things stopped depending on it**
(`_DIR_PAGE_TYPE`, `section_inventory.TEMPLATE`, `bleeding_titles._is_bleed`). Asked after
working out what the split actually costs: *"I can't trust that the distinction between the
2 types has been honored, so let's do the best we can."* The evidence it was not honoured:
the live wiki has `concepts/tim-wu.md` and `concepts/jesse-watters.md` (people),
`concepts/environmental-protection-agency.md` (an organisation), and `concepts/ebola.md` (a
proper noun) — and `rename_page.py` moved pages between directories for months **without
carrying `type:` along**, so a correctly-filed page could still claim the other type.

Worth knowing first what the split does and does not reach, because it is lower-stakes than
it looks. **Linking does not care** — `_build_title_map` globs all four subdirectories — and
**duplicate prevention does not care**, because `_resolve_page` searches `entities/`,
`concepts/` and `synthesis/` by slug, so a misfile never produces a duplicate page later.
What reads the field is `_OPENER`, `section_inventory.py`, `bleeding_titles.py`, and the
relative path in every inbound link.

- **`heal_pages` repairs the field from the DIRECTORY.** Every link to a page encodes its
  directory, `_resolve_page` searches by directory, and the page's own relative links are
  computed from it; the field is read by tools that cannot move a file. So where the two
  disagree, the one that cannot be wrong without the page being unreachable wins, and the
  repair has one answer — absorbed, not reported (principle 1). The **opener is deliberately
  left alone**: renaming `## Definition` to `## Overview` is a content edit,
  `promote_openers.py` is the tool for it, and doing it inside a startup sweep over 13,000
  pages buries a real change in a metadata pass. Those pages are counted and listed instead.
  The check had to be sequenced after the corrupt-type repair rather than `elif`'d onto it,
  or `type: concept}EX_HEAT_CP` in `entities/` healed over two passes instead of one.
- **`Timeline` is on-template for every type.** It was entity-only because the
  unfolding-event template is an entity template, and three things already disagreed:
  `add_timeline_entry` has never checked a page's type, the stub-event smell recognises an
  event page by the SECTION rather than the type, and the split itself is untrustworthy. A
  disease page under `concepts/` that tracks outbreaks was reporting as drift for carrying
  exactly the section the tool maintaining it writes.
- **`bleeding_titles` asks the TEXT first and the field only as a tiebreak.** The filter was
  `type != "concept"`, on the sound reasoning that a page titled "Tariffs" is supposed to be
  linked from the word `tariffs`. The reasoning is right and the field carrying it is not.
  **A capital in the MIDDLE of a sentence is proof the title is a name** — "the finale of
  Lost aired" is evidence, "Tariffs are a tax" at a sentence start is not, which is why the
  raw `cap` count was useless and `cap_mid` is not. Measured on a fixture: that gains a
  proper noun misfiled as a concept, which the old filter hid completely, and loses nothing.

  **The first version of that change went too far**, treating `cap_mid == 0` as proof of a
  common noun, and it dropped three existing cases at once: a page titled "Succession" whose
  name the wiki only ever writes lowercase has no mid-sentence capital, and the lowercase
  links to it are still wrong. **Zero is absence of evidence, not evidence of absence.** The
  field stays as the fallback — demoted from the decision to a tiebreak, which is the most
  it has earned. The three tests that caught the overreach were the ones already there.

**Search's two full-page substitutions ran before any keyword was tested** (`_prefilter_ok`,
`lit_groups` in `search_wiki_core`). Reported as *"search is pretty slow; are there cheap
optimizations we can be doing?"* Measured at 2,000 pages / 17.8 MB: **423ms for a query
matching nothing**, because every page paid `_SYS_FIELDS.sub` and then the link-URL rewrite
— two fresh copies of every page in the wiki, per query, to establish that none of them
matched. This is the autolinker's token-prefilter lesson for the third time, in the one
place that had never learned it.

Both substitutions only DELETE text, so a keyword absent from the raw bytes is absent from
the rewritten text: the raw test can only admit pages that still need the full check. That
alone gave 3.9× on a miss and **10% SLOWER** on a query matching every page, because there
the allocation is pure overhead — so the matching moved onto the lowered copy too. The
substitutions run on it, the exact check is `in`, the score is `str.count`, and every
`re.IGNORECASE` match and `findall` list-build is gone. One allocation now does three jobs
instead of being charged on top of them: **3.6× / 2.7× / 1.4×** at 0%, 16% and ~100% hit
rates, faster everywhere.

**The gate is the part that is easy to get wrong.** The link rewrite turns `](URL)` into
`]()`, so a deletion can forge an adjacency the original never had — a keyword containing
`]`, `(` or `)` can match the rewritten text while being absent from the raw bytes, and a
naive prefilter would skip a page that really matches. Dropping a `sources:` line joins two
lines the same way, but a keyword cannot contain a newline because `query.split()` built it.
So the fast path requires every keyword to be free of bracket characters; anything else
takes the old route and is merely slow.

**The benchmark was wrong before it was right, and that is worth keeping.** The first corpus
drew from a 17-word vocabulary, so every page matched every query and the prefilter looked
worthless — the measurement, not the code, was the thing being tested. A Zipfian vocabulary
of 6,000 words gives realistic hit rates, and only then does the shape of the win appear.
`tests/test_search_prefilter.py` carries a transcription of the ORIGINAL algorithm as an
oracle and asserts the two agree on paths, scores **and order** across eighteen query
shapes, because a faster search that returns something subtly different is not a faster
search.

**One reading and one rendering of a frontmatter scalar** (`fm_scalar`, `fm_quote`), which
is the same lesson as the tags one, found by asking whether it had siblings. It did, two:

- **A backticked title was invisible to the autolinker.** There were nine copies of the
  title regex in two variants — `["\']?(.+?)["\']?` in seven places, `"?([^"\n]+)"?` in two
  — and not one stripped a backtick, so a title the model wrote as code entered
  `_build_title_map` *with* the backticks and could only match text spelled the same way.
  A permanent silent miss. `_resolve_page`'s filename fallback means it did **not** also
  produce a duplicate page — the shared resolver earning its keep. All nine now go through
  `_fm_title`.
- **Quoting without escaping produced invalid YAML, and the readers then disagreed.**
  `create_file` interpolated into `"{value}"`, so a title containing a quote was written
  `title: "The "Big Lie""`, which `_parse_title_fields` read as `The "Big Lie` —
  `.strip('"')` eats every quote at both ends — while the `["\']?` regex read
  `The "Big Lie"`. Two readers, two titles for one page, and the autolinker used the
  truncated one. **This is why "just force double quotes on everything" is the wrong
  instruction**: more quoting without escaping spreads that defect. `fm_scalar` strips
  MATCHED pairs only, one layer at a time, then removes backticks outright (an unmatched
  one is not a pair, and no frontmatter value legitimately contains one).

**A `\uXXXX` escaped TWICE reaches disk as six literal characters** (`parse_tool_args`,
`_decode_stray_escapes`, `_STRAY_ESCAPE_RE`). Reported as *"i get literal ‘ and
’ in titles"*, and **nothing was malformed at any point**, which is why it sat there.
A provider hands a tool call's arguments over as a JSON string, so one `json.loads` is
correct and returns real characters; a model that writes `\\u2019` — escaping the backslash
as well, a habit from writing JSON inside JSON — produces *valid* JSON that parses to the
six characters `’`. The write succeeds, the page renders, `_build_title_map` indexes
it, and the title reads "Trump’s Plan" for ever. **The cost is not only cosmetic**: a
title holding those six characters can only match text spelled the same way, so the page is
unlinkable from every article that mentions it — the same permanent silent miss a backticked
title had.

Four decisions:

- **Decoded at the parse site**, because the escape reaches disk through whichever of the
  five write tools the model called, plus `section`, `date` and `text` on the others. The
  two agent loops each had their own `json.loads` line, so a fix in one would have left the
  other broken — and **which loop serves a round depends on whether a browser is watching**,
  so the bug would have come and gone with the UI and been blamed on the model.
- **Decoded to the character the escape names, not folded to an ASCII quote.** `_esc_flex`
  already treats ’ and ' as one character for matching, so a curly quote costs nothing,
  while flattening one would make a page's title disagree with the article it came from.
- **Code is exempt**, through the autolinker's own fence walk — factored out as
  `_map_in_code`/`_map_outside_code` so the two passes cannot disagree about where a fence
  ends. A page explaining JSON escapes writes `` `’` `` on purpose, and rewriting it
  would destroy the one page in the wiki that is about this.
- **Three shapes are declined and left as visible text.** A lone surrogate is the exact
  input `_atomic_write`'s `errors="replace"` exists to absorb, and decoding one turns six
  harmless characters into a byte that cannot be encoded. A control character was never
  typed, and `\u000a` inside a `title:` line would cut the frontmatter in half. And
  ` ` is declined on a judgement call: a non-breaking space in a title breaks autolink
  matching **invisibly**, where the literal escape breaks it visibly and gets reported, as
  this one was.

**A `path` that swallowed the NEXT argument looped until the day's quota was gone**
(`_repair_path_spill`, `_PATH_SPILL_RE`, `_retry_event`). Asked *"What's happening?"* over
a log repeating this for hours:

    ✗ create_file wiki/entities/berger-montague.md,tags:[ — filename
      'berger-montague.md,tags:[' is not a valid slug…
    ⏳ AI busy — retrying in 1800s (attempt 1/60)

**Nothing was malformed, which is why nothing upstream caught it** — the same shape as
the double-escape above. The provider hands arguments over as a JSON string and that
string was *valid*: the model ran two fields together, so one string came back where two
were meant, `path` carried the opening of `tags`, and `tags` was simply absent.
`parse_tool_args` did the right thing with the wrong input.

Three defects stacked, and the loop is the expensive one:

- **The refusal was locally correct and nothing terminated it.** The model resent the
  identical call every round; `done()` has a refusal cap and this had none. At
  `max_rpm: 1` with the primary out on a per-day quota, each round of that is a 1800s
  wait — hours of quota spent re-refusing one call.
- **It named the constraint, not the call** (principle 4). *"Use
  lowercase-hyphenated-words.md"* is true and leaves the model to apply it; the corrected
  path is computable right there from `_slug_for`, so it is now given — **in the same
  subdirectory**, since a source page steered into `wiki/entities/` would be the
  documented worst case, one violation renamed into another.
- **"AI busy" is the wrong words for a spent daily quota.** 1800s is
  `daily_quota_poll_interval`, so that line meant ~30 hours of phase 1 before the
  indefinite poll even begins. It reads as a hiccup. The two situations call for opposite
  responses — wait, or stop and come back tomorrow — which is exactly why the fallback
  LOG warning already names the quota; the line the user actually reads never learned it.

**The repair is principle 1, and the safety argument is one line:** nothing after `.md`
is ever part of a filename this project accepts, so the intended path is not a guess.
**It is accepted only when the truncated path is one the validator would have taken
anyway** — so a capitalised or underscored stem stays refused, and this can never admit
what a refusal would have caught, which matters because a bad filename is permanent and
appears in every link to the page. It lives at the parse site for `_decode_args`' reason:
the spill arrives through whichever tool the model called and every one takes a `path`.
Only `path` is repaired — a `body` legitimately names a file, and truncating one at `.md`
would silently delete the rest of the page.

Two traps in it. Truncating at the first `.md` *anywhere* cuts a path off at a directory
(`wiki/entities/foo.md/bar.md`), so the match is anchored to the last segment. And
**the test for the quota message grepped the source and matched the comment explaining
the bug**, so `mutate.py` deleted the branch and it passed — the third time this file has
recorded that trap. The fix is the one that always works: make it a function the test can
CALL, which is why `_retry_event` exists rather than a dict literal in the loop.

`heal_pages` decodes the ~13,000 pages already carrying them, because prevention alone
freezes the damage — the lesson `_MANGLED_URL_RE` and `_unlink_in_code` each paid for.
Absorbed rather than reported and with no `LOBOTOMY.md` line, because the escape names
exactly one character and there is nothing for the model to decide (principle 1); a schema
line is what a *refusal* needs.

**And then: *"the heal didn't affect the articles in my reading list with ’ or
whatevers."*** Correct, for two reasons rather than one. A reading-list item is a file in
`raw/`, which `heal_pages` does not walk — and **`raw/` is immutable**, so a listing must
not repair it even if it could. The split is the one `_tidy_for_reading` already made for
the blank-line collapse: **the capture path cleans new stories on disk, the display cleans
every story already there.**

**And this half was not the model's doing at all.** A site that renders its copy out of
embedded JSON leaves `’` in the HTML as six literal characters, and `_clip_fetch`'s
`handle_data` decodes HTML *entities*, not JavaScript escapes. `_fetch_and_patch` then takes
the capture's FIRST LINE as the reading-list title and `list_inbox` three lines as the
excerpt — so one site's habit surfaces as a title, an excerpt and the article you sit and
read. Three doors into the reading list and all three now decode on the way in:
`_clip_fetch` (a fetched URL), `/inbox/add` (a paste, which has no fetch to clean it, and
decoded *before* the slug is derived so the filename comes from the words), and
`add_story.py`. `list_inbox` and `inbox_view` decode for display only — the listing is on
the 8-second poll, which the `"\\u" not in text` early return makes free for a clean item,
and it scans a 100-character title and a 200-character excerpt rather than the article.

**Stated limit:** the raw files already on disk keep their escapes, so an ingest of one
still sends them to the model — harmless, because anything the model writes back comes
through `parse_tool_args` and is decoded, so the wiki pages come out clean. Rewriting
`raw/` to fix the bytes would trade a cosmetic flaw for the one invariant this project
does not break.

**Two bugs in the repair itself, and the tests that caught them are the ones worth
copying.** `fm_quote` escapes a backslash, so a title holding this bug sits on disk as
`title: "Trump\\u2019s Plan"` — a pattern matching ONE backslash ate the second, left the
first, and `fm_quote` re-escaped it on the next write, so **`heal_pages` rewrote the page on
every startup for ever**: a cosmetic repair turned into a drift loop, which is strictly
worse than the bug. And `subn` counts MATCHES rather than substitutions, so a *declined*
escape reported a repair that had not happened and a page holding one lone surrogate wrote
an identical revision on every pass. Both were found by the idempotence test, which is the
same requirement `normalize_timeline` carries — **any pass `heal_pages` runs needs one.**

Deliberately **not** normalized: `type:` (a bare enum, sanitized separately), `created:` /
`updated:` (YAML dates — quoting makes them strings) and `no_autolink:` (a boolean, where
`"true"` is a string that works only by truthiness accident).

**`serve.py` imports with `from agent import (...)`, so `agent.foo(...)` inside it is a
`NameError`** — and `list_inbox` wraps its parse in a `try/except` that swallows
everything, so the symptom was not a traceback but every title quietly falling back to the
filename. The suite touched neither of serve's two tag readers, so the same mistake sat in
the `/wiki/tags` path undetected. Add the name to the import list, and when a helper is
shared across the two modules, test that `serve.x is agent.x`.

**How to reach a page you are about to write to is ONE answer, in `_write_route`.** Three
replies hand the agent that advice — `lookup_titles`' UPDATE group (which `create_file`'s
worklist handback goes through as well), `done()`'s refusal, and LOBOTOMY.md's Step 5 — and
each used to carry its own copy of the reasoning. **The copies disagreed**: on a page over
`_WIKI_READ_LIMIT`, `lookup_titles` said *go straight to `update_section`* while `done()`'s
refusal said *`read_section` first*. An agent told two things does one of them at random,
and the round it spends is real either way. Worse, `_page_shape` had no coverage case at
all, so `lookup_titles` sent the agent to `read_file` a page it was already holding — the
exact waste `done()`'s copy had been fixed to avoid.

The resolution is composition, not round count. Round count alone says go straight to
`update_section` — 2 rounds at any size — and that is wrong because it counts rounds and not
COMPOSITIONS. Reading first is the same two rounds (`update_section`'s refusal hands the
text back, so the blind route costs a round too) but the agent writes ONCE with the text in
front of it, instead of composing blind and then re-deciding while holding a draft aimed at
the section it guessed; an observed 58-page ingest did precisely that, resending Overview
after a refusal that had already named the alternatives. A sunk draft beats a list of names.
That argument does not change at the read limit — only the call does, since `read_file`
returns an outline there — which is why the large-page case is `read_section`, and why
`lookup_titles` listing section names is what makes it reachable. Three routes:

| condition | route |
|---|---|
| session has full read coverage | `update_section` directly, do not read again |
| ≤ `_WIKI_READ_LIMIT` | `read_file` first, then `update_section` |
| larger | `read_section` the named section, then `update_section` |

`ROUTE_LEGEND` is built by quoting the per-page phrases, so a marker cannot appear on a row
with nothing explaining it. The `read_file` outline is deliberately **not** folded in: it
answers a different question — per-section edit vs whole-page rewrite, keyed on the output
budget rather than the read limit — and merging two decisions into one helper is how a
shared answer starts being wrong for one of its callers.

**LOBOTOMY.md had the same advice twice because it had the whole procedure twice.** Step 5
(entities) and Step 6 (concepts) carried 100 identical lines, so the stale wording had to be
fixed in two places and only ever got fixed in one. Step 6 now points at Step 5.
`tests/test_schema_no_duplicate_blocks.py` fails on any repeated run of six-plus non-blank
lines in either LOBOTOMY.md or this file — the schema is prepended to every request of every
round, so a duplicated half-page is paid thousands of times a day, and two copies of a
procedure drift. A repeated bullet or sentence is fine and is not reported.

**A `fetch_failed` raw file deadlocked `done()`.** Nothing was fetched, so there was no
article text — and a fetch-failed ingest has exactly the shape the completeness guards look
for: no source page, no entity pages, no listed names. The agent called `done()` saying so
and was refused with *"this ingest created a source page but no entity or concept pages"* — a
source page it had not created and could not create. It called `done()` again, got the same
answer, and only the refusal cap released it. **No move satisfied the guard**, which is
principle 4's worst case: work demanded that cannot be performed.

`fetch_failed` was already recognised in two other places — `serve.py`'s `on_done` refuses
to mark such an article wikified, and `done()`'s `ingested` derivation reports 0 — so the
gap was only in the completeness checks. `_inbox_fetch_failed()` is checked before them now.
**Absence is not evidence:** an unreadable or missing raw file does NOT count as
fetch-failed, or a path bug would open the gate on every ingest.

The same refusal also claimed "created a source page" unconditionally and then pointed at
that page's lists for the next move, so an ingest that had written nothing was told about a
page it did not have. It now describes what the session actually did, and names
`create_file` when there is no source page yet.

**Creating a source page hands back the lookup for its own `## Entities` / `## Concepts`
lists.** Not merely to save the round — **a lookup taken before the source page exists is
over the wrong set by construction.** From a log: the agent called `lookup_titles` first
with SEVEN names and was told outright that "Patrick Lennox" had no page and not to
`read_file` it. Two rounds later it did. In between it wrote a source page listing TEN
names, so the lookup covered a guess; when the agent went back to work the list it worked
the page's list, which the earlier answer did not correspond to. The handback is over the
committed list, produced in the message that brings that list into existence, and it comes
from `_lookup_titles` itself so the two cannot disagree — read route included, which is
what makes the CREATE group say "there is no file there to read".

**`done()`'s refusal is where the agent re-plans, so it carries the routing too.** It used
to say "read_section the section you are changing" for every unhandled page at any size —
true when written, stale once `lookup_titles` started marking the route. Observed in a
20-round ingest: the agent followed the route for its first two pages, called `done()`
early, met this refusal, and then `read_section`'d all four remaining pages. It did what it
was told. One of those four it had already read IN FULL nine rounds earlier, with coverage
credited, so `update_section` would have gone straight through — the round was spent
fetching what it was holding. Its rows now come from `_write_route` like everyone else's.
**The pattern to watch: any reply that gives procedural advice has to track the tools
underneath it.** That is what produced the duplication above, and the remaining places where
it still applies independently are the `read_file` outline and the four handback refusals.

**A short page is handed back whole; a long one is handed back a section.** The
unread-section refusal used to return the guessed section plus the other sections' NAMES at
any page size, which made it stingier than the tool it stands in for: under
`_WIKI_READ_LIMIT` a plain `read_file` returns the entire page, so one session got two
different answers about how much to show. It now returns the whole page below that limit —
`## Sources` stripped, since it is rendered from the `sources:` frontmatter in the same
payload — and **credits full read coverage**.

Two reasons, and the second is the expensive one. It adds no context the agent could not
already have: the diligent path is `read_file` then `update_section`, which costs the same
bytes plus a round, so this makes the correct path free rather than the guess cheap. And
crediting coverage is what stops the SAME page being refused once per section — an observed
58-page ingest paid one refusal per page, and a page needing three sections paid three.
`update_file` becomes legitimately reachable on that page too, which is a real loosening of
a read-before-write guard, justified because the agent has genuinely seen all of it.

The threshold is `_WIKI_READ_LIMIT` rather than a new constant, so there is one rule instead
of two that can drift. **This superseded an explicit earlier decision** — a test named
`test_the_section_body_is_handed_back_not_the_whole_page` asserted the opposite — so the
replacement says so where that test used to be. Watch the branch split when changing either
path: `tests/test_handback_refusals.py` uses a short fixture and therefore exercises only
the whole-page branch, and the long-page branch's "do NOT re-read" clause lost its coverage
that way; `mutate.py` reported it MISSED, and `tests/test_unread_section_handback.py` now
covers both.

**Hover cards** (`/api/wiki/<path>/preview` + the IIFE in `base.html`). Hovering a wiki
link for 300ms shows title, type, blurb and — only above four — a section count. The blurb
comes from `first_desc_line`, which was **hoisted out of `_rebuild_index`** for this, so a
page's index entry and the card you get hovering a link to it cannot say different things.
Armed on keyboard focus as well as hover, skipped entirely under `(hover: none)`, and the
card is `pointer-events:none` so it can never swallow the click it describes. One fetch per
DISTINCT href, cached for the page's life, because a wiki page carries a hundred links to a
dozen targets. `tests/test_hovercards.py` drives the real script AND the real CSS, both
lifted from the template by regex; it serves the fixture from a **real origin** rather than
`set_content`, because on `about:blank` a relative `fetch('/api/…')` has no base, throws,
and every assertion then fails for a reason unrelated to the code.

**It lives in `base.html` because the chat log and the reading list grew wiki links too**
— asked for after the tool-call lines became links. Moved rather than copied: a second card
is a second set of dwell, cache and placement rules to drift. Two things blocked the reuse
and each would have failed SILENTLY, producing no card rather than a wrong one:

- It was scoped to `.wiki-content`, which neither of those pages has. The delegation
  already fell back to `document`, so only the placement was wrong.
- `isPreviewable` rejected any href containing `#` — and a log link names the exact section
  a write touched, so **most** of them carry one. Fragments are allowed now and stripped
  for the lookup.

A wiki page's own links are written WITHOUT `.md` (`_resolve_wiki_href` strips it, the
route adds it back) while a log link carries it, so `previewUrl` normalizes both rather than
appending unconditionally — which produced `/api/wiki/entities/alberta.md.md/preview`. The
cache is keyed on the PAGE rather than the href, so one page listed once per section is one
fetch. Delegation means links the live stream adds afterwards are covered with no rebinding.

The existing test's lifts had to follow the code to `base.html`; CLAUDE.md's warning about
that test is exactly this hazard.

**The reading view's blank lines came from `_clip_fetch`, not from the renderer**
(`_tidy_for_reading`). Asked to strip extra blank lines out of the reader, and markdown
turned out to be innocent: it already renders two blank lines and twenty as the same
paragraph break. The blank lines were real, in the stored text. `handle_data` appends the
whitespace **between tags**, so HTML indented like ordinary HTML yields
`First.\n\n  \n\n    \n\nSecond.` — lines that LOOK blank but hold spaces, which
`re.sub(r"\n{3,}", ...)` cannot match because the spaces sit between the newlines.
**Measured: three paragraphs of normally-indented HTML produced ELEVEN blank-looking
lines.**

Stripping trailing whitespace first turns each into a genuinely empty line and the existing
collapse then works. Fixed in both places on purpose: in **`_clip_fetch`** so new captures
are clean ON DISK — not cosmetic, since that text is what every ingest round re-sends to
the model — and in **`inbox_view`** for display only, because everything already captured
still carries them and a reading view must never rewrite the file it is reading.

**Trailing-only, never leading.** An indented line that has content is a code block, and
flattening those to tidy spacing would be a worse fault than the one being fixed.

Two presentational changes went with it: a 70ch measure on `.item-reader-html`, and the
"Open original ↗" link, which used to appear only when there was NOTHING to read — exactly
backwards, since "is this the whole article?" is the question you have *while* reading the
captured text.

**Search says it is working, and says so when it fails** (`.search-busy`, the `catch` in
`doSearch`). Reported as *"search is slow, so sometimes I can't tell if it is searching or
not working."* There was no busy state at all: between the keystroke and the results the
popup kept showing the PREVIOUS query's hits, which does not read as pending — it reads as
a **wrong answer**, and search greps the whole wiki so that can last seconds.

The spinner waits **180ms** before appearing. Showing it immediately makes every fast
search flicker, which is its own noise; under that threshold a wait does not register as
one, so a quick search goes straight from old results to new and only a slow one explains
itself.

The worse half was that **`doSearch` had no error handling**. `apiFetch` throws now, so a
failed search was an unhandled rejection — the popup kept the previous query's results and
the message went to the console, so a search that FAILED looked exactly like a search that
found those older things. The error text goes through a `searchEsc` local to that scope,
since the search IIFE had no escaper and an error message carries text the server chose, a
proxy's HTML page among them.

`tests/test_search_busy_state.py` drives the real script and the real CSS from a real
origin. **The delay belongs in the BROWSER, not in the route handler**: sleeping in a sync
playwright handler blocks the driver, so the test cannot look at the page while the request
is in flight, which is the entire thing being asserted — two tests passed that way by luck,
observing the DOM only once the sleep had ended. Wrapping `window.fetch` in the fixture
delays the transport without touching the driver. Give the observation a generous window
too: the spinner lives from debounce+180ms to debounce+delay, and a 400ms delay left ~200ms
to catch it, which fails on timing rather than on behaviour.

**The guard was there; it could not see the list** (`lookup_list_rows`). Reported as *"the
concept list generated at ingest is lower case again"* — "again", because the lowercase
refusal had been working. **Three places read these two sections and each had its own idea
of what a row is**, all three matching `-`, `*` or `+` and nothing else: `create_file`'s
lowercase check, `_listed_names` (what `done()` demands pages for, and the progress
counter), and `sort_lookup_lists`. Measured on the four shapes a model actually writes,
before changing anything — bullets were refused; **a numbered list, a table and bare lines
were invisible to all three at once.** No refusal, no pages demanded, no sorting, and a
source page is immutable after it is written, so the lowercase list is permanent.

This is `_TL_BULLET_RE`'s lesson in the other half of the file, word for word: **reading a
list and writing one are different jobs**, so the reader has to accept every shape the list
arrives in, because anything it does not match is filed as prose and goes not merely
unsorted but **unchecked**. One reader now serves the lowercase check and `_listed_names`,
which is what makes the rows the write path refuses over exactly the rows `done()` will hold
the ingest to — three independent patterns is how a list could satisfy one and be invisible
to the other.

**A bare line counts only when the section has no marked rows at all.** With bullets present
an unmarked line is a continuation or an introduction, and counting it would refuse a page
over "the following concepts appear:" — the not-crying-wolf constraint, which has its own
test class here because widening what counts as a row widens what can be falsely refused,
and a refusal costs a full round at `max_rpm: 1`. A table's separator row and a header whose
first cell is the column's label ("Name", "Entity") are skipped for the same reason: "Name"
is capitalised, so counting it would make a wholly lowercase table look half-and-half and
slip under the majority test. The length cap on a bare line is `_is_lookup_row`'s
discriminator — a name is short, a sentence is not.

**And it came back, one level up: the ROWS were unified and the SECTION match was not**
(`_LOOKUP_SECTION_SPLIT_RE`). Reported as *"The concepts list is lower case again, at least
for one sources page"*. The reader interpolated the literal name into
`r"^#{1,6}\s*%s\s*$…"` — **no `IGNORECASE`, no tolerance for trailing punctuation or
emphasis** — so `## concepts`, `## Concepts:` and `## **Concepts**` matched nothing at all,
while `sort_lookup_lists`, asking `_norm_heading(...) in _LOOKUP_LIST_SECTIONS`, saw every
one of them. Measured before changing anything:

    ## Concepts        rows=4    sorter sees it
    ## concepts        rows=0    sorter sees it     <-- invisible
    ## Concepts:       rows=0    sorter sees it     <-- invisible
    ## **Concepts**    rows=0    sorter sees it     <-- invisible

**Two readers of one thing, disagreeing about what the thing IS rather than what a row
is** — and `_norm_heading` exists for exactly this question, its own docstring saying that
treating such headings as different *"is how a page ends up with 'Key Policies' and 'Key
Policies:' side by side"*. The section names are now `_LOOKUP_LIST_SECTIONS` alone, asked
once, and a test greps `lookup_list_rows` for a second spelling of them.

**The correlation is what makes that the reported shape rather than a theoretical one: a
model that lowercases every name in the list is the same model that writes the HEADING
lowercase.** So the variant most likely to be carrying the defect was precisely the variant
the check could not see — which is why "again" was the right word, and why fixing the rows
alone was always going to leave the commonest case open.

The terminator had to follow the opener: with `[ \t]` required after the hashes a
`##Claims` written without a space does not END the list, so that section's full sentences
are read as names. **Widening what counts as a row widens what can be falsely refused**, so
that one is pinned.

**And the heading was NOT what the reported page had, which is the better half of this
entry** (`lookup_list_sections`). Asked for the page —
`sources/los-angeles-times-2026-california-housing.md` — and its heading is `## Concepts`,
canonical. The real cause is that **the majority test pooled the two lists.** Counted on
that page's own rows:

    ## Entities    0 of 22 lowercase    would not fire alone
    ## Concepts    7 of  7 lowercase    WOULD fire alone
    pooled         7 of 29              not a majority, so nothing fired

**That is structural rather than unlucky, and it is why this is the commonest case rather
than a corner:** an Entities list is people and organisations, which are capitalised by
nature, while a Concepts list is common nouns, which is exactly what the model lowercases.
So the capitalised list **outvotes** the lowercased one nearly every time, and the check was
near-incapable of firing on the shape the report names. Both reports said *"the concepts
list"*, and the pooling is why.

The ratio is per section now and the refusal names which list — it said *"the ## Entities /
## Concepts lists"*, leaving the model to work out which one it had got wrong on a page
where one of them was correct. `lookup_list_rows` is the flat view of
`lookup_list_sections`, because `_listed_names` dedupes across both lists and does not care
which one a name came from, while anything reasoning about a list's SHAPE does; one parser,
two views, and a test pins the pattern being read in exactly one place.

**The fixture is that page's own 29 rows, and the test that matters asserts the fixture is
not a pooled majority** — without it the module could pass on a fixture the old code would
also have refused, proving nothing about the reported page. *A fixture that cannot reach
the code it names proves nothing*, for the sixth time in this file.

**Stated gap, left out of BOTH readers together:** `## Key Concepts`,
`## Entities and Concepts` and `## Concepts Covered` are still not the list. Widening to
them is a separate judgement with its own crying-wolf risk and `LOBOTOMY.md` asks for the
exact headings — and leaving them out of one reader only is exactly the state this bug has
now been twice. `TwoReadersAgreeTest` asserts the property rather than the shapes: whatever
heading `sort_lookup_lists` treats as a lookup list, `lookup_list_rows` must treat as one
too.

**`sort_lookup_lists` is deliberately left bullet-only, as a stated gap rather than a silent
one.** Sorting `1.` rows moves the numbers with them and has to renumber; a table has a
header and a separator that must stay on top. Both are real work with their own failure
modes, against a list that is merely unsorted — so `LOBOTOMY.md` asks for a `- ` bullet
list and says the check reads the other shapes anyway, so none of them is a way around it.

**A source page's `## Entities` / `## Concepts` are sorted** (`sort_lookup_lists`), in
`create_file` and in `heal_pages` — the latter because a source page is immutable to the
LLM once written, so an existing one can be ordered nowhere else. They are lookup tables,
which is what `_is_lookup_row` already treats them as. **`## Claims` and `## Timeline` are
deliberately not sorted**: the first is prose in bullet form that reads top to bottom, the
second is chronological and belongs to `normalize_timeline`. The key is the row's text with
links flattened and case folded, since on disk these rows are already autolinked and raw
text would sort by `[` and then by target path.

### Reading a large page

`_read_file` on a wiki page over `_WIKI_READ_LIMIT` (20,000 chars) returns an **outline** —
frontmatter, every section name, each section's size and its opening `_OUTLINE_PREVIEW`
chars — not the text. It used to return the first 20,000 chars and then instruct the model
not to work from them, so the ingest paid for that chunk on every subsequent round.

`offset` defaults to **-1, not 0**: "no offset given" and "offset 0" are different
requests. Without an offset you get the outline; with an explicit `offset=0` you get a
paged chunk. That distinction is load-bearing — the Regenerate Workflow rewrites a whole
page with `update_file`, which requires full read coverage, which requires paging to be
reachable.

**And `read_section` never learned that lesson, which is how an ingest was handed a task
it could not perform** (`_section_handback`, `_section_rewritable`, `_section_outline`).
Reported as *"he read it and then tried to nuke it?!?"* over this log:

    ⚙ read_section wiki/entities/donald-trump.md § Key Policies & Actions (2026)
    ✗ update_section … — this would cut 'Key Policies & Actions (2026)' by 100%
      (93637 chars of prose now, 895 in what you sent; links are discounted)

**The model was not misbehaving and the guard was right.** `_read_section` returned
`body[start:end]` with **no size cap at all** — 93,637 chars, ~23,000 tokens — while
`max_tokens` is 16,384, so the output budget is ~65,536 chars. **The section was 1.4×
everything the model can emit in one response.** It read all of it, could not reproduce
it, and sent the only thing it could: a summary. There was no legal move, and the shrink
guard's long branch then said exactly the right thing (*don't retry a condensed version,
call `append_section`*). Principle 4's worst case arriving through a READ rather than a
refusal.

Two costs, and the quiet one is worse. The loud one is ~23,000 tokens re-sent on every
remaining round of that ingest, which at `max_rpm: 1` is the most expensive thing in the
run. The quiet one is that **the payload cannot be acted on as a rewrite at all**, so
those bytes buy a refusal instead of a merge.

**Two doors hand a section back and both were uncapped**, so they share one helper:
`read_section`, and `update_section`'s unread-section refusal. Capping either alone routes
the model into the other one round later and changes nothing — the same
two-readers-of-one-thing shape this file keeps paying for.

The threshold is **`_read_file`'s own whole-page rewrite rule** (`max_tokens * 4 // 2`),
not a new constant: three places already ask "can this be rewritten whole", and a fourth
is a fourth thing to drift. Above it the reply carries the section's *blocks* — paragraphs
and list items, with sizes and openings — so the agent can still see that its new material
is already covered, which is the one thing a merge was buying.

Three things it has to get right:

- **`max_blocks` is load-bearing, not tidiness.** Bounding each block's preview bounds
  nothing: the shape this exists for is a section grown one bullet per ingest, so 600
  short bullets outlined to a payload **larger** than the text it stood in for — a cap
  that makes the expensive case more expensive. The first version had exactly that hole.
  Measured after: 54,599 → 7,156 chars on the bullet shape, 36,078 → 2,592 on the prose
  one.
- **The refusal's prose has to follow its payload.** It said "MERGE your changes into it",
  which above the cap instructs the model to merge into text it was never given —
  principle 4's worst case again, one violation renamed into another. Above the cap both
  the handback and the surrounding refusal name `append_section`, and both rule out
  re-reading, since `read_section` now returns the same outline.
- **Read coverage is still credited for a capped read.** Withholding it looks more honest
  and is worse: it would bounce the agent into `update_section`'s refusal for the same
  outline a round later. The gate on a condensed rewrite is the shrink guard, which
  already names `append_section` for exactly this size.

**The underlying defect is not fixed by this and is now reported instead: that section is
write-locked except for growth.** Walk the options on a section past the rewrite budget —
`update_section` is refused for shrinking; `allow_shrink` needs it re-emitted whole, which
exceeds the budget; `update_file` is steered to the section tools well below that size;
`append_section` succeeds **and only ever makes it bigger**. A one-way ratchet, so every
future ingest can add and none can ever consolidate. `page_report.py`'s new **RATCHET**
check reports it, kept distinct from `PILE` because the two call for different work: a
pile is untidy and an LLM pass repairs it, while this **cannot be repaired by the agent at
any cost** and needs a human. It imports `_section_rewritable` rather than copying the
rule, and a test asserts `page_report._section_rewritable is agent._section_rewritable` —
two copies would disagree about which sections are stuck. The real repair is splitting one
into its own page, which is a judgement about the subject, so there is no `--apply`.

Also observed on that page and not fixed: the heading is `Key Policies & Actions (2026)`,
a bolted-on date qualifier that `_absorb_date_qualifiers` exists to strip. It predates the
guard, and nothing sweeps existing headings — and `page_report.py`'s own docstring already
records why a mechanical fix is unsafe there, since stripping the date collides it with
`(2025)` into a duplicate.

**`mutate.py` reported the second door MISSED and the test was the thing at fault — this
file's oldest trap in a new disguise.** The assertion was
`assertNotIn(self.text, out)`, and `old_text` is `body[start:end].strip()` while the
fixture's paragraphs end in a trailing space from `"word " * 900`. So **that assertion was
true whatever the code did**: with the refusal reverted to a raw dump the reply was 41,502
chars and all eighteen tests passed. Previous occurrences were a test grepping a string
the code and a COMMENT both contained; this one never mentions a comment, which is the
point — **the root cause is not grep, it is an assertion pinned to an exact string that
can stop reaching the code with nothing saying so.** It measures the PROPERTY now (the
reply is bounded relative to the section) and fails with the number:

    AssertionError: 41502 not less than 10205 : the unread-section refusal is
    dumping the section: 41,502 chars for a 40,822-char section

Two more fixture faults, both familiar. A small-page fixture asserted the per-section
branch's "MERGE" wording and got the WHOLE-PAGE branch's "REVISE", because that refusal
only reaches the per-section branch above `_WIKI_READ_LIMIT` — the identical branch-split
trap recorded for `test_handback_refusals.py`, where `mutate.py` reported the long branch
MISSED. And a fixture reusing the name `Overview` built a page with two of them, so
`_find_section` returned the template's copy.

**And `mutate.py` itself accepted a pattern matching nothing and called it a pass.**
`mutate.py "section-handback|page-report"` printed `0 caught, 0 missed, 0 stale` and
exited 0 — byte-identical to a clean run — because the argument is a plain substring test,
not a regex and not a list. A run that verified **no guard at all** was very nearly read
as six CAUGHT. That is the chromium-launcher shape exactly: breaking the launcher made 65
tests SKIP and no runner counts a skip as failure, so **the defect and its own symptom are
indistinguishable** and the only fix is to make the empty case loud. A zero-match pattern
now exits 2 and says the argument takes one pattern at a time.

### The MCP server, and whose output budget the guards mean

**`tools/mcp_server.py` puts an LLM's judgement where the report-only tools stop.** Asked
for as *"I made a mcp for another app. How about mcp for lobotomy? Then I can get you to
rewrite pages..."*, and it lands on a gap written down here six times: `overview_drift.py`,
`page_report.py`, `bleeding_titles.py` and `RATCHET` all refuse an `--apply` because the
repair is a judgement about what the page is for. A machine can FIND those; only judgement
fixes them.

**And it was built for the wrong TRANSPORT, which is the first thing to know about it**
(`/mcp`, `_McpLoopbackClient`, `_mcp_remote_auth`, `mcp_server.handle_message`). Reported
as *"Im using claude in apps on my phone and windows. so like i have no server... There's
no filesystem access anywhere in this program. I don't understand what you've done."* —
correct on every count.

`mcp_server.py` is a **stdio** server: a process an MCP client LAUNCHES on the machine the
client runs on, talking over stdin and stdout. That shape needs a Python interpreter, a
checkout and a key file sitting beside the client, and it is what Claude Code and a
desktop config use. An **account-level connector** is the opposite arrangement —
Anthropic's backend connects OUT to an HTTPS URL, from infrastructure that will never run
this repo — so there is no machine of the user's in the picture, nothing to put a file on,
and a phone is certainly not one. **Everything the settings page said about saving
`~/.lobotomy/mcp.json` on "the machine running the client" was true and unreachable.**

The question *"Who is `~` in this scenario?"* has no good answer, and that was the tell.

**The transport was the ONLY thing wrong, which is why the fix is small** — and worth
noticing as a pattern: the useful half had been built correctly for a user who did not
exist. `/api/mcp/*` already does the work, the three key tiers already exist, and the
JSON-RPC dispatch was already written without reference to stdout. `/mcp` is the HTTPS
mouth on the same body, and `mcp_server.handle_message` decides what every method does for
BOTH transports. `handle()` is now a four-line wrapper that prints what it returns, so the
two cannot drift about which tools exist or what a refusal says — the most-repeated bug in
this file.

**The design was confirmed by a working deployment rather than by documentation**, which
matters because the third-party accounts of the wire protocol contradict each other and
Anthropic's own docs do not describe what the connector sends. The user's other
application serves MCP from its own web app the same way, and its summary settles every
open question: stateless, one JSON-RPC message per `POST`, plain JSON back, **no SSE
stream and no session id**, a static bearer in an `Authorization` header with the client
set to "No sign-in", and tools the credential cannot use hidden from `tools/list`. The
protocol-version list came from there too — a declared set (`2025-06-18`, `2025-03-26`,
`2024-11-05`) rather than echoing whatever arrives, because reflecting an arbitrary string
claims support for a wire shape nobody has read, while answering only with our own refuses
a newer client that would have worked.

Four decisions:

- **`_McpLoopbackClient` duck-types `mcp_server.Client` and dispatches through the REAL
  WSGI stack.** `call_tool` turns a tool call into a request against `/api/mcp/*`;
  reimplementing eight tools' argument marshalling in the route would be a second copy of
  the one thing least worth having two of. Going through `app.test_client()` rather than
  calling the view functions means a connector's tool call takes exactly the route, the
  auth check and the guards an external HTTP caller takes. It carries no `_send`, and a
  test says so: the network transport is the one thing this class exists to replace.
- **One URL, and the capability follows the KEY** — a departure from this file's own "a
  route's address is its tier", and the right one here: a connector is configured once
  with one URL and one credential, so a second URL for the curation tier would mean a
  second connector and a user choosing between them per question. **The authorization is
  unchanged**, which is the whole safety argument: every tool call still goes through the
  real `/api/mcp/*` route, each of which checks its own key, so presenting `mcp_key` and
  asking for a merge is refused *there*. The bearer only decides which key is forwarded and
  therefore which tools are ADVERTISED, and `tools/list` hiding one is a courtesy rather
  than a control. A test drives exactly that: the write key calling `merge_pages` is
  refused by the route.
- **`GET /mcp` answers 405**, which the transport spec permits for a server offering no
  standalone event stream. Holding an SSE stream open would park a thread of the server
  that also renders the wiki and runs ingests, for a feature nothing here needs — and this
  file already has a chapter on what thread contention costs that machine.
- **Every call is logged**, because a development sandbox cannot test against claude.ai
  and only the jail can. Without the line, "it never arrived" and "it arrived and I
  answered something it disliked" look identical — the exact unreadable-silence failure
  recorded above for slow GETs.

**And the first version of that line logged the METHOD, which is half a diagnostic**
(`_mcp_request_label`, `_mcp_outcome`, `mcp_server.call_preview`). Asked *"Can the mcp log
line include some info on the request?"* — and the answer is that every interesting entry
read `MCP call: tools/call`, which says a request arrived and nothing about what it wanted.
The access log already says that much. **This line is the only record of what a connector
does**: an ingest's tool calls stream to the chat page and are saved to a transcript, and
nothing anywhere recorded an MCP client's.

One line per MESSAGE now, naming the tool, its target, the outcome and the duration:

    MCP read_page wiki/entities/acme.md § Overview | ok, 30 chars | 1ms
    MCP merge_pages wiki/a.md -> wiki/b.md dry_run=True | ok, 273 chars | 2ms
    MCP write_page wiki/entities/acme.md content 59 chars | ok, 129 chars | 2ms
    MCP write_page wiki/sources/x-2026-y.md content 31 chars | REFUSED: wiki/sources/ …
    MCP tools/list | ok, 8 tools | 0ms

Five decisions in that, each of which was wrong in the first draft:

- **`call_preview` lives beside the tool catalogue**, in `mcp_server.py`, so a tool whose
  arguments change is edited next to the thing that declares them.
  `agent.tool_arg_preview` is the same idea for the AGENT's tools and is deliberately NOT
  reused: only `search_wiki` appears in both tables, so it would have labelled one tool of
  eight and fallen through for the rest — which looks like it works.
- **Page content is never written to the log.** `content` is a whole page and
  `old_text`/`new_text` are passages; the preview reports their SIZE. A log is read,
  grepped and pasted into bug reports, this project has already filled a disk with its own
  log volume once, and the size is the useful half anyway — it is what
  `_truncation_refusal` reasons about. Its test asserts a unique string in the body does
  not appear in the line.
- **Arguments are whitelisted, not "everything except".** A tool added later with a bulky
  or sensitive argument is then unlabelled until somebody names it, rather than dumped
  into the log by default.
- **The outcome is read from the BODY, not the status.** A refusal here is a `result` with
  `isError`, never a transport error, because every guard names the call that works and the
  model has to read that text — so `200 OK` is true of a refused call and useless. The
  line carries `REFUSED:` and the first 140 characters of the refusal, whitespace
  collapsed, since which guard fired is the thing worth finding.
- **Pipe-separated, because the preview already contains an arrow.** The first version
  printed `merge_pages a.md -> b.md -> ok`, which invites reading `b.md` as the outcome.
  And **the protocol and `Accept` headers moved to `initialize` only**: that is where
  transport negotiation is the suspect, and on every other line they are two values
  repeated for ever.

A notification is logged although it has no reply, or the first thing every client sends is
invisible and silence stops meaning "nothing arrived". And the label is wrapped in a
`try/except`: logging a call must never be the reason it fails.

**The settings page was the actively misleading part and is rewritten around the URL.** It
now leads with the connector address and the one header, says "No sign-in" and that
nothing is installed and no file is saved, and names the one real prerequisite: the server
must be reachable over HTTPS from the internet, since Claude connects to it rather than the
other way round. The local-client file is kept and demoted into a `<details>`, because it
is still the right answer for Claude Code — the one case where a machine with a filesystem
is actually involved — and the test that pinned the old wording was **moved rather than
deleted**, since the claim it protected (the page cannot set what belongs to another
computer) is still true of that case.

**Found while testing it: `tools/auth.py` computed `WIKI_DIR` and its three file paths
at import, and nothing rebound them** — the captured-path trap this file documents, in the
one module `TempWiki` could not reach. `update_settings` from any test therefore wrote the
repository's REAL `wiki/.user.json`, and the harness caught it, which is what it is for.
**Fixed in its own change** (see the Tests section): the paths resolve at call time, the
harness rebinds them and supplies an account, and the fresh-container failures above went
to zero. These tests still patch `_api_key` rather than writing settings, because what
they are about is which key a route accepts, not where it is stored.

**The budget four guards derive their thresholds from is the CALLER's, not `config.json`'s**
(`output_budget_tokens`, `output_budget_chars`, `output_budget`,
`_MAX_OUTPUT_BUDGET_TOKENS`). `_section_rewritable`, `_read_file`'s `_rewritable` and its
whole-page steer, and `update_section`'s shrink refusal all read
`cfg_int("llm", "max_tokens")` directly — correct for the configured provider and wrong
for anything else. **So the guard shipped the week before would have locked this server
out of its best job**: at 16,384 tokens the 93,637-char section comes back as an outline,
and the sections where that bites are exactly the RATCHET ones no agent tool can repair.
A guard whose own docstring says the limit is *"what the model can emit in one response"*
has to ask which model; config is the default, never the answer.

`output_budget(n)` is `write_reason`'s shape for `write_reason`'s reason — serve.py's
threads are reused, so a budget left set would apply to whatever that thread served next,
an ingest silently running with an MCP client's limits. It is deliberately **not** cleared
by `init_session()`, which is the opposite rule for the opposite reason: a write reason
belongs to one JOB and leaking it mislabels the next one's history, while a budget belongs
to the CONNECTION. And a declared budget is **clamped**, because a client is trusted to
know its own limit and not to switch a guard off by claiming an infinite one.

**Two design decisions, both load-bearing:**

- **It is an HTTP client of the running server, never a second process editing `wiki/`.**
  The ingest split was deferred because it *"turns a single-writer wiki into a two-writer
  one, which is exactly what the autolinker's cache invalidation assumes is not true"* — and
  a filesystem MCP server is that same writer arriving through a different door. Through
  `/api/mcp/*`, serve.py stays the only writer and every edit inherits `_atomic_write`, the
  history snapshot, the autolink and the ownership inheritance. It is also the only design
  that reaches the data: the wiki is on the jail and the client is not, so a filesystem
  server would read an empty tree. `NoSecondWriterTest` parses the module with **AST** to
  assert it imports nothing server-side and opens no files.
- **The write tier is by CREDENTIAL, and that superseded "the write guards stay ON".**
  That line was reasoning about the agent tools and the *ingest* failure mode — a summary
  growing a sentence per article, a section per headline, a model composing blind over a
  40-minute unattended run. Asked to separate the two: *"I don't want the script and dumb
  Gemini to have access to this, but the mcp is higher access for higher quality, more
  human interactions."* So the ingest agent keeps **every** guard and its tool table gains
  nothing, while a caller presenting `mcp_key` gets the web editor's shape:
  `/api/mcp/write` (whole page, one call) and `/api/mcp/replace` (`agent._replace_text`
  shared, not reimplemented).

  **The budget must never become an authorization parameter**, and that is the trap this
  design exists to avoid: it is self-declared and unverifiable, so if latitude scaled with
  it any client would escalate by claiming a bigger number. It sizes a READ, and on the
  write path a larger declared budget makes the truncation check fire *sooner* relative to
  the text — stricter, never looser. Two tests drive a truncated write and an immutable
  page at 16k, 64k and 400k and require the same refusal at each.

  What the tier drops is the accretion machinery a directed reorganize is not doing:
  read-before-write coverage (stateless, and a rewrite has the text by construction), the
  40% shrink refusal (**consolidating IS shrinking** — that guard catches a model running
  out of room, which `_truncation_refusal` replaces), the heading rules and the
  summary-accretion check. What it keeps is structural: containment,
  `immutable_page_reason`, and truncation.

**`immutable_page_reason` closed a hole the editor had and the agent tools did not**
(`wiki_save`, `_section_guard`, `_mcp_write_target`). Asked for as *"Close the holes. If I
need to I have vim."* — the right call, and the reason the gap was tolerable until now: a
shell on the box is a deliberate, visible way round, where an unguarded HTTP route is an
accident waiting for whoever next writes a client. The editor refused only a path outside
`wiki/` and a page that was not there; the agent tools also refused source pages and the
generated ones. **One rule described here as an invariant, holding on one door and not the
other** — so it is one function now and a test asserts `serve.x is agent.x`.

Neither refusal is stylistic. A **source page is a snapshot of what a raw source said**, so
editing one rewrites the evidence a synthesis was drawn from. And `log.md`/`index.md` are
**not revertable** — `_snapshot_version` skips both — which disqualifies them on its own,
since every other write in this system can be undone from `/wiki/<path>/history`.

**`_truncation_refusal` is the one guard the editor legitimately lacks and an MCP write
legitimately needs, and the asymmetry is not about trust:** a human editing a textarea does
not silently stop typing at a token ceiling, and a model does. `update_file`'s 40% shrink
rule is the wrong answer here because consolidating a page *is* cutting it, so the test is
for the SHAPE of a truncation rather than its size — it ends mid-thought (the direct
signature: a cut response stops on a bare word), it fills the caller's own declared budget
to within 5%, or it lost the frontmatter or H1, which sit at the TOP and so indicate a write
that did not start at the beginning. A big *deliberate* cut gets a flag
(`acknowledge_shrink`) rather than a wall — `allow_shrink`'s bargain — which is acceptable
precisely because every one of these writes is revertable.

**The mid-thought test deliberately has no flag, and the asymmetry with
`acknowledge_shrink` is the whole reasoning.** A flag saying *"I meant to stop there"* is
exactly the flag a response that stopped involuntarily would set, because it cannot tell:
`acknowledge_shrink` works because the caller knows something the server does not — that
it intends a cut — and nothing is known here that the shape does not already say. So the
escape is a different CALL rather than a louder claim, `replace_text`, which the refusal
names and which succeeds. Principle 4 is satisfied without a switch that turns the check
off. What it DID need was narrowing: a page whose last line is a heading ends on a bare
word by construction — an empty trailing section, `## Sources` with the list injected by
the server — so that shape is exempt, or the guard refuses a legitimate page for looking
like a cut one.

**`_mcp_path` validated one string and handed on another.** Containment is decided by
RESOLVING, which is why `wiki/../etc/passwd` is caught where a prefix test would pass it —
but the raw string was then returned, and it differs from the resolved one for anything
carrying `.` or `..`, so every caller resolved it again for itself. Nothing was exploitable;
what was missing is that **the check that passed and the write that landed described the
same file only by agreement.** It returns the normalised form now.

**And the editor's own one-get-one-write is not reproducible for a large page, for a reason
that is physics rather than policy.** Asked *"Like I do when I use the editor"* — and the
browser holds those 223,659 bytes: you change a paragraph and it posts all of them back
without retyping them. **A client has to emit every byte it writes.** So a whole-page write
is honest under ~128KB and `replace_text` is the real editor-equivalent above it, since
quoting a passage costs a few hundred characters against fifty-six thousand tokens of
regeneration. That is why `replace_passage` is described to the client as the tool to
prefer.

**Five fixture faults in one run, and the first is the best of them.** `PAGE` ended with
`"word " * 900`, so the truncation guard **correctly refused the test's own fixture** for
ending mid-thought. The others: the write routes are POST-only, so the "every route is
behind the key" loop was getting 405 before auth ran and passing while proving nothing; the
stub client had no `post`; and two assertions pinned the tool set at three names.

**A test that asserted the opposite had to be rewritten rather than deleted.**
`test_the_read_only_half_exposes_no_write_tool` was true in phase 1 and became a lie the
moment writes existed — a suite still claiming read-only over a live write route is worse
than no assertion. It pins the tier now: the five tools exposed, and none of
`create_file`/`done`/`add_timeline_entry`, which belong to an ingest folding in a source.

**And `mutate.py` reported MISSED for a mutation that was a NO-OP.** It was
`return None or ("wiki/sources/…")`, which evaluates to the string, so nothing changed and
nothing failed. **A MISSED verdict has three causes, not two:** the guard is untested, the
test cannot reach it, or *the mutation does nothing* — and the runner cannot tell them
apart. Read the mutation before believing the verdict.

**The key lives in a FILE and is managed from `/settings`** (`_api_key`,
`/settings/mcp-key`, `load_client_config`, `load_server_config`). Asked as *"Key should be
in a file, not environment. User settings page has all the mcp stuff settable there?"*
The first version read `$LOBOTOMY_MCP_KEY`, on the argument that a command-line argument is
visible in `ps`. That argument is true and **does not reach the conclusion**: an env var is
readable from `/proc/<pid>/environ` by the same user, is inherited by every child, and —
the part that actually decides it — **an MCP client sets one by writing it into the
client's own JSON config**, so the secret lands in a file either way. The only real
question was whether it lands in a file something can check the permissions of. So a
world- or group-readable key file is **refused, not warned about**: a warning goes to
wherever the client sends stderr, which is frequently nowhere, and a loose file is strictly
worse than the variable it replaced.

**Only the KEY half is settable on the page, and saying otherwise would be a promise it
cannot keep.** The base URL and the output budget belong to the machine running
`mcp_server.py`, which the server cannot reach — so the page hands those over as a
`~/.lobotomy/mcp.json` to save, and says in as many words that it cannot set them. The
page shows the file; the file is the client's own configuration.

Two stores, one precedence, in `_api_key`: `config.json` is the deploy-time default and
`wiki/.user.json` is what the settings page writes, and **settings wins** because a click
that does not take effect is worse than a config file quietly shadowed — the page says
which store a live key came from, so neither is a mystery. `.user.json` rather than
`config.json` deliberately: the settings page already owns that file and the server already
writes it safely, while `config.json` holds the LLM api_key and the admin password, and
teaching the web app to rewrite THAT file is a bug one typo away from destroying the
provider credentials. `config.py` reloads on mtime, so a hand edit is still picked up live.

**A key present in settings is authoritative even when EMPTY, and that is what makes
Revoke work.** `config.json` may hold a key this server should no longer accept, so
revoking stores `""` rather than deleting the entry — delete it and the old key keeps
working, which is a revoke that silently did not happen. `None` is absent; `""` is revoked.
A damaged `.user.json` falls back rather than raising, and `_api_auth` answers 501 on an
empty key, so the failure direction is closed.

**`api.mcp_key` is a separate secret and `_api_auth(key_name=…)` is one implementation.**
`push_key` rides on a phone and in a browser bookmark and can only add a reading-list item;
`mcp_key` reads every page in the wiki, so revoking one must not depend on the other. What
makes it safe lives in that one function: it fails closed when no key is set rather than
letting `"" == ""` authenticate everyone, and compares with `hmac.compare_digest`.

**The connector learned every rule by refusal, which breaks a rule this file states**
(`INSTRUCTIONS`, `CURATE_INSTRUCTIONS`, `instructions_for`). Asked *"Does the mcp have
documentation somehow? Does it get good information on how to use it?"* — measured before
changing anything: `initialize` returned `protocolVersion`, `capabilities` and
`serverInfo` and **nothing else**, so the whole documentation surface was eight tool
descriptions of 69–590 characters. `write_page` and `merge_pages` are genuinely good — each
names what refuses it and points at the preferred tool — and `search_wiki` at 69 chars did
not mention that the query takes `in:`, `tag:`, `after:`, `before:` or `OR` at all, so five
filters that exist were unreachable by a client that could not guess them.

The asymmetry is the finding: **the ingest agent gets the whole of `LOBOTOMY.md` prepended
on every round, and the connector got nothing equivalent** — against this file's own line,
*"a guard added in code needs a matching line in LOBOTOMY.md. Discovering a rule by refusal
costs a round; reading it in the schema costs nothing."*

`initialize`'s optional **`instructions`** field is the protocol's own slot for it, read
once per session before any tool call. Four decisions:

- **Over MCP a round is milliseconds, so the round-trip argument is weaker here and is not
  the reason.** What justifies it is the two rules a client would otherwise satisfy by
  writing something **wrong that nothing refuses**: a hand-written markdown link (stripped
  by the autolinker later, so the write reports success) and a hand-written `## Sources`
  (re-rendered from frontmatter on the next pass). Those are not latency, they are silently
  discarded work — and a refused write is still a composed page thrown away.
- **Tier-scoped, mirroring `tools_for`.** Describing `merge_pages` to a write-key client is
  that function's own documented failure moved into the prologue: the model spends a call
  discovering a tool it was never offered. The write key yields `curate_key=""` in
  `_mcp_remote_auth`, so the two tiers already agree, and a test drives the real route
  rather than a stub — pinning `instructions_for` alone would not have covered the half
  that decides which tier a bearer gets.
- **Deliberately short, and that is a cost decision.** It is sent every session whether or
  not it is needed, so it carries only what cannot be derived from the tool list.
  `LOBOTOMY.md` is ~56KB and is the *ingest* agent's operating document — a curation client
  is editing pages that exist, not deciding how to fold in a source. A test bounds it and
  says in its failure message that the answer to needing more is an MCP **resource** the
  client can fetch on demand, not a longer prologue. Copying the schema in would be a
  second place for those rules to drift, which is this file's most-repeated bug.
- **Properties, not prose, in the tests.** This is a documentation string, so an assertion
  pinned to its wording fails on every improvement to it — the grep trap in its natural
  habitat. What is pinned is that each read-only page class is named, that the link rule and
  the generated-section rule are stated, that the heading rules carry **both** halves of the
  recent reversal (a client reasoning from "no dates in headings" picks the worse name), and
  that the destructive call's `dry_run` default is stated.

One fixture fault, the ordinary kind: `create_file` takes `body` and `update_file` takes
`content`, and a test passing `content` to `create_file` was refused for having "no sections
at all" while holding twelve.

**Read-before-write needs no new machinery, which is worth knowing before the writes
land.** These calls are stateless, so coverage from one does not survive into the next and
`update_section` will refuse a blind write — and that is fine, because the refusal **hands
the section back and credits coverage**. A blind write costs one extra round trip and then
succeeds. Over MCP that round is milliseconds; the reason those handbacks exist at all is
that it costs ~60s at `max_rpm: 1`. Nothing has to be invented and no guard weakened.

**Three bugs in the first cut, each found by a test rather than by reasoning:**

- **`search` returned a `PosixPath`**, which is not JSON and would have 500'd the route.
  It returns `rel` now — the wiki-relative string every other tool speaks, and the one a
  caller feeds back to `read_page`; the absolute path is the server's filesystem layout
  and nothing a client needs.
- **`_mcp_path` leaned on `serve.HISTORY_DIR`.** `serve.py` does `from agent import
  HISTORY_DIR`, which binds the **value** at import, so the containment check silently
  passed everything under a rebound wiki — the captured-path trap this file documents,
  committed immediately after reading about it. It tests `".history" in rel.parts` now.
- **The report shipped 331KB to describe a 40KB page.** Dropping the parsed section bodies
  was not enough: a `REPEAT` finding quotes **both** copies of a paragraph, so nine similar
  ones make thirty-six pairs, and the page this tool was written for is 223KB. Excerpts are
  clipped to `_MCP_EXCERPT` and each check is capped at `_MCP_MAX_FINDINGS` (15, the CLI's
  own default), with `<check>_total` kept so a capped list says what it stands in for
  rather than looking complete. **`_section_outline`'s `max_blocks` lesson one level
  down: bounding the obvious container bounds nothing while the items inside it are
  unbounded.**

**And the suite was not running any `serve.py` test at all, while reporting OK.** `flask`
is absent from a fresh container, `serve.py` calls `sys.exit(1)` on a missing dependency,
and unittest discovery dropped all **24** `serve`-importing modules without a word — so
every "green" run in that state measured a suite with the whole web layer missing,
including the runs that followed changes to `serve.py` itself. **The chromium-launcher
shape a third time: a module that cannot import is dropped, and a drop is not a failure.**
Two traps in fixing it: `pip` here targets a different interpreter from the `python3` that
runs the suite (`python3 -m pip` is the only reliable form), and with flask present the
run went to **109 failures + 7 errors** purely from the gitignored `wiki/.user.json` —
the fresh-container fragility recorded above, which is **now fixed**: `auth.py` resolves
its paths at call time and the harness supplies the account, so the suite passes with no
developer artifact present.

**`test_probe_logging`'s constant-time check was grepping for a variable name.** It
asserted the literal `hmac.compare_digest(auth[7:].strip(), push_key)`, so renaming that
variable — in order to have ONE auth implementation serve two keys — reddened a test whose
property was never in danger. It spies on the call now, which is the only version that
tracks the behaviour instead of the spelling, and a plain `!=` still fails it.

**Two of the new tests were worthless as first written, and both are shapes to watch.**
`test_the_budget_travels_with_every_request` asserted against the test's own `StubClient`,
whose `get` is three lines the test wrote — so it checked that a stub does not do something
the stub was never written to do, while `Client.get`, the method that actually adds the
parameter, went untested; it drives the real client through a patched `urlopen` now.
`EventContractTest`'s lesson exactly. And `NoSecondWriterTest` **grepped for
`_atomic_write` and found it in the module's own docstring**, which explains that edits
inherit it — so the test failed on correct code for mentioning the thing it forbids. That
is this file's recurring trap committed inside the test written to prevent a different one;
reading the parse tree is what tells prose from a call.

**And then the SAME trap twice more in its replacement, which is the real lesson.** Adding
the key file meant `mcp_server.py` legitimately reads two files, so "opens no files" had to
go — it was forbidding the feature, not a hazard. The narrower version, "names no `wiki/`
path", then matched the module's own **docstring**, which promises that very property; with
docstrings excluded it matched a tool **schema description** whose entire job is to show the
client what a path looks like (`"wiki-relative, e.g. wiki/entities/donald-trump.md"`).
Three static attempts, three false positives, every one of them prose.

**The property was never about string literals.** It is that every tool's data arrives over
HTTP — so the test drives each tool against a stub and requires exactly one `/api/mcp/`
request, which no amount of prose can satisfy by accident and which keeps holding as the
module grows file handling. The generalisable form: **when a static check keeps matching
text that describes the behaviour, the behaviour is what wants asserting.** Reaching for
grep a fourth time was the mistake, not the fourth pattern.

**No: you cannot say "rewrite the Donald Trump page" and have it arrive in one get and
one write, and asking that found a defect.** Three separate reasons, worth knowing before
the write tools land:

- **`_WIKI_READ_LIMIT` is a fixed 20,000 and does NOT scale with the caller's budget.**
  Only the four REWRITE guards were threaded; the read cap was not. So a 223,659-byte page
  comes back as an outline unless the caller pages through it with explicit offsets —
  about twelve calls. That is deliberate rather than missed: `update_file` requires full
  read coverage and paging is the only way to earn it.
- **A whole-page rewrite of that page cannot be emitted in one response.** 223,659 chars is
  ~56,000 output tokens. At the corrected default the page is NOT rewritable and the
  93,637-char section IS, which is exactly the right split.
- **`DEFAULT_BUDGET_TOKENS` shipped at 200,000, and that was a false claim.** It declares
  ~800,000 characters in one response, which no model emits, and **four guards scale off
  that number** — so it taught them to approve a rewrite that would run out of room. A
  rewrite that stops early is precisely the silent condensation the shrink guards exist to
  catch, and the page-level guard refuses a body cut over 40%, so **223KB truncated to
  140KB is a 37% cut that slips UNDER it and reaches disk.** Corrected to 64,000. The
  lesson generalises: **a client-declared limit the server cannot verify is a guard
  switched off politely**, so the default has to be a number the client can actually meet
  and a test has to pin the bound. `_atomic_write`'s snapshot is what makes any such write
  revertable, and it is the only reason this was a near miss rather than a loss.

The designed path for that page is section by section (`LOBOTOMY.md` §6b, `allow_shrink`,
destination first), and the real repair is splitting the RATCHET section into its own page
— which is several calls by nature, because it is several decisions.

### The curate tier: merge, rename, and the one operation that could not be undone

Asked for as *"There are a couple command line tools like merge pages and rename. Can
those be added as a higher level mcp options? Like new priv level. My store is kind of a
mess, and I'd like you to help clean it."*

**A merge could not be undone, and that had to be fixed before exposing it to anything.**
`merge_page` writes the SURVIVOR and never writes the loser, so `loser.unlink()` walked
straight past `_atomic_write` and therefore past `_snapshot_version` — whose own docstring
calls itself *"the backstop that makes [data loss] recoverable regardless of whether the
guard that should have caught them works."* What `wiki/.history/<loser>/` held was the
content from before the loser's LAST write, not its final state, so **a merge that carried
the wrong lines lost the difference permanently** — and `_claims` and `--carry` have each
already been repaired for exactly that. One call closes it: the final content is
snapshotted under `write_reason("merge")`, so `/wiki/<loser>/history` still answers for a
page that no longer exists. The page is still gone; what changes is that what it SAID is
not. **Merges run before this kept no final state and nothing can recover them.**

**And the URL that sentence advertises 404'd** (`_resolve_wiki_history_or_404`,
`_history_page_text`, `page_history`'s `_live`). Found in the code review of the commit
above, and it undercut the whole claim: `_resolve_wiki_page_or_404` aborts on a missing
file and `page_history` opened the live page unconditionally, so **the one history that is
the only copy of anything was the one history you could not open.** The snapshot was real
on disk and unreachable through the address `/api/mcp/curate/merge` hands back. *A backstop
nobody can reach is not a backstop*, and the fix had to be in both halves — capping one
door and not the other is this file's own recurring shape.

A deleted page is the **empty current version**: `page_history` reports it with `deleted:
True` and size 0, the newest revision holds what the page last said, and `Revert` on that
row puts the page back — through `_atomic_write`, so the undelete inherits the ownership
handling like any other write. **The existence test moved rather than going away**: what
stands in for "the file is there" is "a history directory for it is", so a typo in a URL
still 404s instead of rendering as a page somebody deleted. And only the HISTORY tolerates
a missing page — the page view, the editor and the preview still say it is gone, which a
test pins, because a 200 there would claim a page exists.

One captured-path trap closed on the way: `_history_dir_for` used the `HISTORY_DIR` this
module **imported**, and `from agent import HISTORY_DIR` binds the VALUE. That was harmless
while it only built a path to read and decides a **404** now, so a stale base would report
"no history" for a page that has some — and every test in the new module would have passed
against the real tree while proving nothing. It and the two traversal checks resolve it at
call time (`_history_root`).

**The Edit button was offered on every page the save route refuses** (`wiki_edit`,
`immutable=`). Closing `wiki_save` against source and generated pages left the door's
HANDLE in place: a source page handed you a textarea, your edit, and then the refusal —
the same class as every "text typed into a box and lost" report here, arriving from the
opposite direction. The refusal was correct and came *after* the work. The rule now holds
at all three doors plus the route itself, since a hand-typed `/edit` must not reach an
editor either, and the button is replaced by a `Read-only` marker carrying the reason: a
control that is simply missing is a bug report waiting to be filed.

**Two tools had to be extracted before a route could reach them, and CLAUDE.md had already
said so.** `rename_page.py` was 205 lines of top-level script with NO functions and
`find_duplicate_pages.py` 54 — the shape this file already recorded as the cause of a real
bug: *"the one maintenance tool whose logic is not in `agent.py`, so nothing in-process can
reach it — which is exactly how its copy of the generated-pages bug went uncovered while
`merge_page`'s was caught. Worth moving into `agent.py` like the others."* Exposing them
over HTTP was the forcing function. `agent.rename_page` and `agent.duplicate_page_groups`
now hold the logic, the scripts are thin CLIs, and a route, a test and the CLI share one
answer — rename's behaviour is unit-testable in-process for the first time.

**The library returns the CORRECTION; the caller composes the command.** Moving the logic
nearly lost principle 4: the script printed a copy-pasteable
`python3 tools/rename_page.py … --title "…"` on a bad slug, and `agent.py` cannot know its
caller's flag names. So `rename_page` returns `suggested_path` and `title_unchanged`, and
the CLI spells the command. A library that emitted CLI prose would be guessing at its
caller's interface; one that emitted only the rule would be the constraint-not-the-call
failure this file keeps recording.

**And one of the two commands it spelled did not work** — the `title_unchanged` hint
printed `rename_page.py <new> <new> --title "…"`, which `rename_page` refuses outright
(*"destination already exists"*). Principle 4's own failure inside the function written to
satisfy it, and the giveaway was there in the output: the same path twice. The rename has
already happened by then; what is left is one frontmatter field, so the hint names the page
to edit instead. **A copy-pasteable command is only better than a rule if somebody ran
it.**

**A page must never link to its own file** (`strip_self_links`). Reported by an MCP
client in the middle of a real cleanup — *"if the surviving page mentions the old name
('also the Labor Department'), the merge links that phrase to the page itself with a bare
relative path. When the page is then renamed, that link breaks"* — confirmed on two live
pages and removed by hand on both. **Worth noting for what it says about the MCP tier: the
first bug it found was in the curation tools themselves, and the suite had 1,953 tests
without covering it.**

**The reported cause was the autolinker and it is not**, which is the first thing the new
module asserts. Measured before changing anything: `_autolink` already excludes a page's
own title AND its aliases, so a page whose body names itself is left as prose. The
self-link is made by **`merge_page`'s repoint loop** — the survivor legitimately linked to
the loser, the merge repoints every link that pointed at the loser, and the survivor's own
link is one of them.

**Why two of these sat on a live wiki unnoticed, which is the part to keep.**
`os.path.relpath` to a sibling is a BARE filename, so the merge wrote
`](department-of-labor.md)` — and that **resolves** perfectly well while the page keeps
that name. `/wiki/lint` reports links that do not resolve, so there was nothing to see
until a rename moved the file and turned a useless link into a broken one. A correct-looking
link that resolves is invisible to every check here; the autolinker's own `_BARE_PATH`
entry records the same shape, where a mangled link "renders as an ordinary sentence with
two plausible links".

Three call sites, one helper, and the distinction inside it is the whole design:

- **No fragment → strip to plain text.** The link goes nowhere the reader is not already.
  Note that **skipping it would have been worse than either option**: the loser is about
  to be deleted, so a skipped link dangles immediately. Plain text is the only answer that
  is still right afterwards, and it is what `rename_page` already does to a link whose
  display text the rename has made wrong.
- **With a fragment → keep the fragment alone** (`](#timeline)`). A link to one's own
  section is real navigation, so stripping it would lose something — and a bare fragment is
  both correct and rename-proof, where repointing the path would break again on the next
  rename. **Fix the shape rather than the target.**
- **`rename_page` never looked at the renamed page's own links.** Its loop skips `src`
  deliberately — that page's content is being rewritten and written to `dst`, so repointing
  it in place would be undone — but "skip it" silently included its links. `repointed: 0`
  was the reported symptom, and it reads as *there was nothing to do*.
- **`heal_pages` repairs the pages already carrying one**, because prevention alone freezes
  the damage — the lesson `_MANGLED_URL_RE` and `_unlink_in_code` each paid for, and this
  time the damage is known to be on disk because that is where it was found. Absorbed
  rather than reported (principle 1): a link to the page you are reading has one right
  answer. Idempotent by construction, which `normalize_timeline`'s entry explains is
  mandatory for anything in that sweep.

One reporting detail: the strip is counted as `self_links_stripped` rather than folded into
`repointed`, because the merge CLI prints "N page(s) repointed" and calling a removal a
repoint is a small lie in the one line a reader checks.

**A merge read the whole wiki and resolved a path per LINK** (`merge_page`'s repoint
loop, `rename_page`'s). Reported from a live cleanup as a merge that *"timed out twice but
went through"*, twice over, with the reply each client got being the worst available one:
*"The call failed after a long wait. The tool may have run. The outcome is unknown."*

**It had run.** Checked on disk rather than reasoned about: the loser was gone, the
survivor intact at 47,148 chars, and only ONE merge could have landed — once the loser is
deleted the retry refuses with "not found", which is why a merge is safe to retry where
`replace_passage` is not.

**Neither curate tool had the `basename not in` prefilter**, which this file already
records the autolinker's group 1 paying 19× for. The loop reads every page in the wiki in
full and then runs `_MD_LINK_RE.sub` over all of it with a callback calling `.resolve()` —
a filesystem syscall — **for every markdown link on every page**, plus `loser.resolve()`
re-evaluated inside that callback, which is a second syscall per link. Measured on a
3,002-page fixture carrying 75,020 links, repointing 20 pages:

    realpath() calls   162,056  ->  3,554      46x
    dry-run scan         2.61s  ->   0.16s     16x
    pages repointed         20  ->      20     (identical)

Only **0.67%** of the wiki mentioned the loser at all; the rest was the waste. The live
wiki is four times that size and `donald-trump.md` alone carries 2,351 links, and a real
merge adds a history snapshot per repointed page on top of the scan.

**The safety argument is one sentence: a link can only resolve to the target if its final
path component IS the target's filename** — `.resolve()` of `a/b/../c.md` still ends in
`c.md` — so a page whose text does not contain that name cannot link to it. Lowered on
both sides, because one lowered copy per page is far cheaper than the regex and syscalls
it skips and **being wrong here is not the autolinker's kind of wrong**: a page wrongly
skipped keeps a link to a page that is about to be DELETED. It assumes no symlinked
directories under `wiki/`, which is the same assumption the rest of the tree makes.

**Its PRESENCE cannot be mutation-tested**, the same as the per-line gate and lazy
compilation: removing it makes these tools slower and not wrong. So
`tests/test_repoint_prefilter.py` is an oracle — the prefiltered scan must agree with an
unfiltered one about which pages link to the loser, where "unfiltered" is reproduced by
admitting every page — and the two mutations break its CORRECTNESS as the realistic
copy-paste bug, prefiltering on the other page's filename. The saving is asserted by
**counting syscalls, never by timing**, for `test_inbox_listing`'s reason. The fixture
covers the `../entities/../entities/` shape explicitly, since that is the path form the
soundness argument turns on.

**Not deferrable, which is why this had to be the fix.** The two MCP write routes answer
before linking because the write is already durable and the link pass only costs LINKS.
A merge's repointing is not link polish, it is correctness: the loser is deleted at the
end of that loop, so answering first and repointing later would leave a window of links
dangling at a page that no longer exists.

**`test_mutation_anchors` earned its keep a third time in one session**, in 50ms: hoisting
`loser.resolve()` out of the callback moved `merge: generated pages are not repointed`'s
anchor, which would otherwise have gone unverified until somebody ran the full sweep to the
end. *An anchor is a dependency on a spelling.*

**`api.curate_key` is a third tier, justified by blast radius rather than by taste.**
Everything in the write tier touches ONE page and is revertable from that page's history.
`rename_page` rewrites every inbound link across the whole wiki — hundreds of pages, plus
a file move and a history move — and `merge_page` DELETES a page, the only destructive
operation in the system. **Revoking the ability to delete pages without revoking the
ability to fix a paragraph is a distinction worth a key**, and `_api_key` already serves
any number of them. The budget is still not an authorization parameter: these routes do
not read it at all.

Three decisions inside it:

- **`merge` defaults to `dry_run: true`**, alone among every route here. A merge refuses
  while the loser still says anything the survivor does not, and that refusal — listing
  the lines — IS the useful output, so the default call is the one that reports rather than
  the one that destroys. Both halves mirror it and each has its own mutation: **a
  destructive call whose default differs between client and server is how you delete a page
  you meant to preview.**
- **The duplicate scan sits behind the WRITE key, not curate.** It is read-only: knowing
  which pages collide changes nothing, and it is the report you need before deciding
  whether a merge is even right.
- **The curation tools are advertised only when the key exists**, and the key is picked
  from the ROUTE rather than the call site. A tool that always answers 501 is worse than
  one that is not offered — the model spends a call discovering it and the refusal names no
  move it can make — and choosing by route means a curation route added later cannot be
  accidentally authenticated with the lesser key by whoever writes its `call_tool` branch.

**"The tools can't list every page" was the wrong diagnosis of a real gap**
(`_singular_title_key`, `duplicate_page_groups`'s second pass). An MCP client running a
cleanup sweep could not find a single singular/plural duplicate and concluded *"the
Lobotomy tools can't list every page, so the only way to find all the pairs is to read the
wiki's filenames on Tigger"* — and asked for shell access to the jail.

**The enumeration was never missing.** `duplicate_page_groups` already walks every page,
and `wiki/index.md` already publishes the list. What is missing is in the matching rule:
`_norm_title_key` lowercases, strips parentheticals and legal suffixes, rejoins acronym
letters and drops a leading "the", and does **no stemming at all** — so "Tariff" and
"Tariffs" are two unrelated strings that never shared a group. A shell would not have made
the tool any better at finding the next pair, and it is exactly the second process on the
jail that the MCP tier's whole design exists to avoid.

**The workaround offered in the same breath was also wrong**, which is worth recording
because it was checked afterwards rather than before: `read_page wiki/entities/index.md`
is refused. `_read_file` blocks any page whose STEM is in `_WIKI_META_STEMS` (`log`,
`index`), and the MCP read route shares `_read_file` rather than reimplementing it — so
the per-directory indexes are blocked too, and the curate tier inherits a rule written for
the ingest agent. The page renders fine at `/wiki/index.md` in a browser, so this is a
scope rule rather than a boundary; whether the read tier should keep it is open and was
not changed here.

**The fold is a SECOND key, deliberately not folded into `_norm_title_key`.** That key
also feeds `lookup_titles`' SIMILAR suggestion while an ingest is deciding where to write,
and naive `-s` stripping turns "Texas" into `texa` and "Physics" into `physic`. A key that
only ever asks a question can afford a bad guess; one steering a write cannot. A mutation
pins the separation, because merging them is the easy wrong change.

**The safety argument is that a bad fold is invisible unless it collides.** This groups
titles that ALREADY EXIST and never reports a group of one, so "United States" folding to
`united state` costs nothing — nothing is called that. The fold is only ever seen when two
real pages land on it. What remains is a genuine false pair where a plural is its own
subject — "Customs" the agency against "Custom" the tradition, "Arms" against "Arm" —
which is why the group carries `match: "plural"` and sorts after the exact ones: **a
report that cannot say which rule found a pair makes its strong findings read like its
guesses.** Endings that only look plural are protected before the `-es` rules fire
(`ss`/`us`/`is`/`as`/`os`), so `glass` survives while `glasses` still folds onto it, and
only the LAST word is folded — the head noun is final in these titles, and folding every
word multiplies collisions without reaching more real pairs.

**The two groups overlap on purpose, and a test found the claim was overstated.** The
first version of the comment said the `len(keys) > 1` condition "keeps it from restating
the exact groups". It keeps it from emitting a *second* entry for spellings that already
collided — but where both apply, the plural group lists the exact group's pages too:
"Tariff" and "The Tariff" collide exactly, "Tariffs" folds onto them, and the plural group
carries all three because the decision in front of the reader is which of the three
survives. They share a `key` and are told apart by `match`, which is also why the test
helper had to look groups up by rule: by key alone it silently returned whichever sorted
first, and the assertion passed over the wrong group.

**The sweep that prompted this named the constraint the tool must keep**: *"keep the merge
step itself separate from detection… Export Control(s) needed its 'How It Works' section
moved over, and Third-Country Deportation(s) had facts that existed on only one page."*
That is already the shape — the scan is report-only and `merge_page` refuses while the
loser still says anything the survivor does not — and the plural pairs make the refusal
*more* likely to fire, not less, since a singular and a plural page are the case most
likely to each hold something the other lacks.

**And then the report could not SHOW them, because two correct decisions met**
(`_DUPLICATE_MATCHES`, `groups_scanned`, `_MCP_MAX_DUPLICATE_GROUPS`). Reported by the same
cleanup client one step later: *"I can't start them yet, because of how the duplicate
finder reports results: it shows only the first 15 groups, and the plural pairs sort after
all the exact matches. Last time there were 145 groups in total, so the plural ones are all
below the cutoff."*

**Neither half was a bug, which is exactly why this sat there.** The cap is honest — the
reply says `145 group(s)` and `(showing 15)`, so nothing ever claimed to be complete — and
the sort puts `exact` first deliberately, because *"a reader who meets a doubtful plural
pair at the top trusts the whole report less"*. Put together on a report of any size, they
place **every** `plural` group past the window with no way to step over it. The fold was
added so those pairs could be worked through, and the report could not show the thing it
had just learned to see.

Both halves of the fix are cheap because the expensive half is untouched:
`duplicate_page_groups` reads every page either way, and `match`/`offset`/`limit` only
choose which of its answers are serialized. Four decisions:

- **An unknown `match` is refused, not ignored.** A typo falling through to "everything"
  hands back 15 exact groups to a caller that asked for plurals, which reads as *there are
  no plural pairs* — a confident wrong answer about the one thing being looked for. The
  refusal lists the accepted values, and a test follows it and asserts they work.
- **`groups_total` counts the groups that MATCHED**, never every group in the wiki.
  Backwards, a caller stepping `offset` through a filtered view is told how long some other
  view is and paging cannot terminate. `groups_scanned` keeps the whole report's size in
  view so a filtered answer still says what it was drawn from, and an offset past the end is
  an **empty page rather than an error** — that is how a pager knows it is done, so the
  dispatch says "that is the end of the list" rather than the sentence it gives a genuinely
  empty report.
- **`limit` is clamped rather than refused**, `output_budget`'s choice: a caller asking for
  more than the ceiling wants as much as it can get. The ceiling exists because this file
  already records a report that shipped 331KB to describe one page.
- **The line that says an answer is partial now names the next call.** It said only
  `(showing 15)` — true, and naming no move — so it now gives the range, the next `offset`,
  and on an unfiltered page that `match='plural'` reaches those pairs directly. Principle 4:
  the whole report was a refusal that named a constraint.

**`mcp_server.py` may not import `agent`** — `NoSecondWriterTest` asserts that with AST —
so the filter vocabulary and the two bounds are a **declared copy**, pinned by a test rather
than shared. That matters more than it looks: the numbers appear in a tool DESCRIPTION,
which is the only documentation a connector gets before its first call, so a stale one is a
lie told to every client. Inside the server they are one name — the first version of this
change spelled the set twice and wrote a comment claiming it had not.

**The CLI never had this and is left alone**: `find_duplicate_pages.py` prints every group,
so the window is an MCP payload concern rather than a terminal one.

**The fixture has to reproduce the SHAPE, not the rule.** Twenty-two exact groups and four
plural pairs, with an assertion that the plural groups really are behind the cutoff — a
three-group fixture proves the filter works and says nothing about the reported bug, which
is this file's five-times-recorded fixture trap in its natural habitat. One ordinary fault
on the way: `call_tool(client, name, args)`, and a test calling it `(name, args, client)`
got `unknown tool: {...}` — the argument dict reported as a tool name.

**`server/discover` — the probe in the log was a mandatory method we did not implement**
(`handle_message`). Observed on the live server:

    MCP server/discover | JSON-RPC error -32601: method not found: server/discover | 0ms

Asked as *"whats that search error?"* It is not a search error, and the first guess — that a
client was probing a non-standard method — **was wrong, which is why it was checked rather
than asserted.** `server/discover` is in protocol revision **2026-07-28** and the current
draft; it is the stateless replacement for the `initialize` handshake (SEP-2575), and
**servers MUST implement it**. Nothing was broken: `-32601` is the spec's own required
answer for a method a server does not implement, the client fell back, and the connector
worked all session. The line existing at all is this file's MCP logging rule paying off —
without it, "the connector never called" and "it called and I refused something" are
indistinguishable.

**The spec was READ, not inferred, and two fields a reasonable guess gets wrong:**

- **Identity is `_meta["io.modelcontextprotocol/serverInfo"]`, NOT a top-level
  `serverInfo`.** `initialize`'s shape does not carry over, and copying it would have
  produced a field no client reads.
- **`cacheScope` is `private` where the spec's own example says `public`**, because this
  answer is scoped to the presented CREDENTIAL — a curate key is told about `merge_pages`
  and a write key is not, so a shared cache could serve one client's advertisement to
  another. Copying the example verbatim is the bug here.

**`supportedVersions` names the versions we actually serve, and that is the whole
judgement.** Answering `2026-07-28` would claim the modern era wholesale: no handshake, a
protocol version in every request's `_meta`, an `MCP-Protocol-Version` header validated
against it with `-32020` on mismatch, a required `Mcp-Method` header, `-32022` for an
unsupported version, and **404 for an unknown method**. None of that is implemented. This
file already records what claiming an unread wire shape costs — the server was built for the
wrong transport entirely — so the honest answer is the one a modern client can act on: it
learns we are legacy-era and uses `initialize`, which is exactly what it already does
successfully.

**The 404 rule is therefore a stated divergence rather than an oversight.** It belongs to
the modern HTTP binding, which we do not claim; and flipping the status of every
unknown-method reply risks a working connector reading `404` on the endpoint URL as
"endpoint gone" rather than "method not found". Nothing observed needs it.

**`ttlMs: 0`, and a live symptom is the argument.** Reported in the same hour: *"the refresh
still shows the same 8 Lobotomy tools"* — the pre-session catalogue, against a server whose
committed code advertises 11 to a curate key and 7 to a write key (verified by running
`tools_for`, not by reading it). The server log settled where the staleness lived: three
`MCP tools/list | ok, 8 tools` lines, **all of them before the restart**, and none after —
so the connector never re-fetched from the new process, which is a claude.ai-side cache and
not a server fault. The advertised set also changes the moment a key is generated or
revoked, and this tier's own rule is that advertising a tool which then answers 403 is worse
than not advertising it. The response costs under a millisecond, so caching buys nothing.

**The handshake could not say which code was answering** (`server_version`, `version_stamp`,
`deployed_version_cached`). Asked *"is there a version mcp call so you can confirm we're all
speaking the same language?"* — there is, and the honest answer was that it existed and said
nothing: `serverInfo.version` was the hardcoded string `"1"`.

**The question came out of an hour spent establishing something a handshake should have
stated in one line.** The log said `tools/list | ok, 11 tools` while two independent clients
listed the pre-deploy 8, and nothing reachable from inside a client could tell which code it
was talking to. Diagnosing it took the server log, a schema validation pass over all eleven
tools, and a comparison of the `instructions` text against the committed source to date one
client's handshake.

**The version travels on the CLIENT object**, the same duck-type channel as `curate_key` and
`budget`, because `mcp_server.py` must not import the server — `NoSecondWriterTest` asserts
every tool's data arrives over HTTP, and reading the jail's `.version` directly is exactly
the second-reader shape that test forbids. A stdio client on somebody's laptop legitimately
does not know, so `unknown` is a real answer rather than a failure.

**`deployed_version()` must not sit on a request path.** Its fallback runs `git log` in a
subprocess with a 5-second timeout; it is memoised in `deployed_version_cached()`, which is
sound because the answer cannot change while the process lives — deploy.sh rewrites
`.version` and then the server is restarted. A test counts the computations rather than
timing them.

**The stamp is in `instructions` because that is the only part of the handshake a model
reliably SEES.** A client shows `instructions`; it does not generally show `serverInfo`. So
the prologue's first line names the running version and how many tools this credential is
offered, and it detects staleness from both directions: an OLD handshake names an old
version, which settles it against the deployed one in a step; a CURRENT handshake whose
tools went missing disagrees with its own count, which points at the client. **It cannot
diagnose its own absence** — a session whose catalogue predates the line lacks the line too —
so the bootstrap bites exactly once.

**Two tests asserted literal containment and had to be rewritten rather than loosened.**
`test_the_orientation_tier_matches_the_TOOL_tier_through_the_real_route` and
`test_the_curate_text_is_additive` both did `assertIn(write_instructions, curate_instructions)`,
which held while the curate prologue was the write one with text appended. The stamp is
deliberately **per tier** (7 tools against 11), so the two now differ in their first line
while the property those tests exist for is untouched. They compare the shared prose now —
**the letter changed; the intent did not**, the same resolution this file records for
`test_the_scan_does_not_grow_with_the_number_of_items`.

**`test_mutation_anchors` earned its keep a second time in one session**, catching both
`mcpinstr` anchors in 50ms: one was anchored on the `serverInfo` line this change rewrote,
and the other on `instructions_for`'s body. Twice in two commits is the rate at which an
anchor rots when the code around it is being edited — which is the argument for checking it
on every ordinary run rather than at the end of a mutation sweep nobody finishes.

**`test_mutation_anchors` earned its keep again, in milliseconds.** Adding this block gave
`"instructions": instructions_for(client),` a second occurrence, which made an existing
mutation **ambiguous** — `mutate.py` refuses that, so the guard would have gone unverified
until somebody ran the full mutation suite to the end. Re-anchored on the preceding line.
*An anchor is a dependency on a spelling, and a second copy of that spelling is as breaking
as deleting it.*

**Which source a passage came from, and the rule that it is never guessed** (`which_source`,
`_record_provenance`, `_prose_keys`, `cite_sources`). Asked for by a curation client moving
facts off the Trump page: *"for a few facts I moved, I couldn't tell which of the Trump
page's 731 sources they came from… I'd rather tell you than guess which ones they are."*
Asked here as *"can you do anything about sources? I don't really see how this could be
programmatically done"* — and the skepticism was worth testing, because most of it was
already on disk.

**Route 1 needed no code at all and is the one to reach for first.** Each `wiki/sources/`
page holds the claims drawn from one article, `search_wiki` already supports `in:sources`,
and the client already had that tool — so a distinctive phrase usually finds the page that
reported it, at any age, because source pages are immutable and never pruned. It is a
suggestion rather than proof (the wording there is the ingesting model's paraphrase), and
`which_source` labels it as one.

**Route 2 was also already stored and nobody could ask for it.** Every ingest revision
stamps its source slug as the third `__` part of the filename, so the wiki has `git blame`.
**The off-by-one is the whole risk, and it was verified against known ground truth rather
than reasoned about**: revision `R_i` holds the content from BEFORE the write at `T_i`, so
the write that INTRODUCED a passage is stamped on the revision immediately **below** the
first one whose content contains it. Taking the stamp off the matching revision names the
NEXT source along — wrong on every row. A three-ingest fixture with known answers is what
established that; reading the storage comment was not enough.

**And the honest limit, which inverts what I expected when I started: blame mostly fails on
exactly the pages that need it.** `_HISTORY_KEEP` is 50 revisions per page, and a page with
731 sources has had far more writes than that, so the revisions that introduced an old fact
are long gone. It is exact where it answers and says "pruned" where it cannot.

**Route 3 is the answer to "blame from the beginning of time, moving forward"** — the same
information with the bytes thrown away: a 16-hex key per sentence and the source that first
wrote it, appended to `wiki/.provenance/<page>.ndjson`, never pruned, tiny next to the
revision copies it outlives.

Five decisions in it, each of which was wrong in a first draft:

- **A page first seen by the store is BASELINED, not attributed.** Recording "every sentence
  I have not seen before came from the source I am ingesting now" would, on its first run
  over a 500,000-character page, falsely attribute four thousand sentences to one article.
  The first encounter writes every key with no source — *this text predates the record*,
  which is the honest claim — and only later sentences are attributed.
- **Nothing is attributed without LOCATING the passage.** The first version inferred
  "introduced by the newest write" from the revision loop finding nothing, so any failure to
  match produced a confident wrong source. It answered a baselined sentence with
  `revision blame (exact)` naming the wrong article — **a guess wearing the label of a
  finding, which is the one outcome this function exists to prevent.** Caught by a probe
  with known answers, not by a test written afterwards.
- **Headings are stripped before keying.** `_sentences` on a real page yields
  `'# Acme ## Overview An older fact.'` as ONE sentence, because a heading carries no
  terminal punctuation. That is consistent between writer and reader while both split the
  whole page — which is why the record looked correct — and it breaks the moment a caller
  asks about a passage on its own, which is the entire interface.
- **`.ndjson`, not `.md`, and that is the safety argument rather than a detail.**
  `wiki_pages()` is `rglob("*.md")` with one hand-written exclusion for `.history`, and this
  file already records what a second such directory costs: a deleted page leaves a
  `.history/entities/united.md/` DIRECTORY carrying its name, and a tool that forgot the
  exclusion "found" the deleted page and repaired live links into the history store. A
  non-`.md` store is invisible to every `*.md` walker **by construction**, rather than by an
  exclusion N tools must each remember. Append-only for the matching reason: a torn append
  costs one unparseable line the reader skips, where a rewritten JSON object would cost the
  page's whole record.
- **First writer wins**, because a sentence deleted and reintroduced by a later source was
  still first said by the earlier one.

**`cite_sources` is the other half, and it answers a reported timeout as well as a
nuisance.** Reported as *"adding three sources to the midterms page means sending all 13,000
characters again"*, alongside *"writes to the Trump page time out, even small ones, though
they do eventually save"*. **It does not autolink, and that is the point rather than an
omission**: the body is untouched, only the frontmatter list and the `## Sources` block
rendered from it, which carries its own links — so the cost is one read and one write
whatever the page's size, where a whole-page write of 500,000 characters spends ninety
seconds in `_autolink` against 20,000 titles. Additive only, for `_merge_sources_field`'s
reason (a source is evidence of what the page rests on, so removing one is a page edit), and
**a slug naming no source page is refused rather than written** — the whole purpose of
asking which source a passage came from is to avoid guessing one into frontmatter, and a
dead citation is worse than a missing one because it reads as provenance.

**The first client to READ those schemas found three things wrong with them, and one was
my own summary rather than the code.** A curation client opened both definitions before
using either — *"I'll open both definitions now so I'm working from the schemas and not my
guess"* — and reported back. All three held up:

- **The confidence order was stated backwards, by me and not by the tool.** I had
  described the three routes as *"in order of confidence: source-page search, revision
  blame, provenance"*, and the schema says the opposite: *"a permanent provenance record
  and revision blame are exact, while source-page candidates are a suggestion to confirm,
  not a finding"*, with `which_source`'s own docstring reading **"best evidence first"**.
  What I had actually read was this file's *"Route 1… is the one to reach for first"* —
  which means **cheapest and most available** (it needed no code at all), not most
  trustworthy. **Two orderings, collapsed into one.** The client said it would follow the
  definition unless told otherwise, which was right, and the schema needed no change.
- **Two of the three answers that mean "cite nothing" were undocumented.** The description
  named `'Unknown'` while the code also emits a **pruned** answer (the page has been
  written to more often than `_HISTORY_KEEP` holds, so the write that introduced the
  passage is gone) and a **baselined** one (the text predates the provenance record). A
  client meets those cold with no way to know they are not sources. This is the file's own
  rule — *discovering a rule by refusal costs a round; reading it in the schema costs
  nothing* — failing in its quietest form, since neither is a refusal: both are
  successful answers that must not be acted on.
- **`cite_sources` said "slug" in its prose and "wiki/sources/… paths" in its parameter**,
  and the normalizer makes no such distinction: it strips a leading `/`, strips a `wiki/`
  prefix, appends `.md`, and reduces anything not already under `sources/` to its
  basename — so `nspm-7`, `nspm-7.md`, `sources/nspm-7.md` and `wiki/sources/nspm-7.md`
  are one citation. The description now says it takes either, and **the claim is pinned
  behaviourally as well**: a test cites one spelling and requires every other to come back
  as `already`, which is only true if all four resolved to the same stored form.

**Asserting on description TEXT is this file's oldest trap, and this is the exception that
shows what the trap actually is.** The trap is grepping for a string when the BEHAVIOUR is
what matters — a test that passes because a comment contains the word. Here the string IS
the deliverable: it is the entire documentation a connector gets before its first call, so
its content is the thing to pin. The slug-or-path half is a claim about the code, so that
half gets a behavioural test too. **Which assertion is right depends on whether the string
is describing the product or is the product.**

The generalisable part: **the first reader of a description is the one who finds it
wrong**, and that reader is not the person who wrote the tool. Three defects sat in two
schemas through a full mutation run and 2,136 green tests, because nothing in the suite
reads a description the way a client does — as the only thing it knows.

**A write that had entirely succeeded was reported as an unknown outcome**
(`deferred_autolink`, `_spawn_autolink`, `_autolink_worker`, `_LINK_THREAD`). Reported by
a curation client deleting a duplicate paragraph from `donald-trump.md`: *"The call failed
after a long wait. The tool may have run. The outcome is unknown."*

**It was not unknown to the server.** `_replace_text` calls `_atomic_write` and only then
`_autolink_now` — deliberately, so a linking failure cannot lose the text — so at 496,625
characters against 22,174 titles the edit was durable and snapshotted in history while the
link pass ran on, and nginx answered before the route did. Verified after the fact by
counting rather than by reasoning: the section had held several near-identical copies of
that paragraph in the morning's `page_report`, and afterwards carried **exactly one** block
with a ceasefire label and **one** paragraph containing its signature sentence — and the
survivor was labelled *"Refinery Strikes"* where the deleted quote said *"Refineries
Strikes"*. Different block. The deletion landed.

**A timeout on a succeeded write is the worst available reply**, and worse than a slow one:
the client cannot tell whether to retry, and on a page carrying several near-identical
paragraphs a retry is how you delete a second one. It asked instead, which was right. On
that page *every* `replace_passage` would have behaved this way, so for the length of a
cleanup the tool had no usable success signal on the one page the cleanup was aimed at.

**This is `/save`'s fix one door along, and the argument is stronger here.** That route did
its capture before answering, so a bookmarklet beacon sat behind a 44-second autolink; the
repair was to answer first and work on a thread. Here the work the reply describes is
*already finished* when the link pass starts — `"Replaced N chars with M"` does not depend
on linking having happened — so sending the reply first gives up nothing at all.

**The safety argument was one sentence and it was FALSE, which cost a day's curation
work — see the compare-and-swap entry below.** It read: *"an overlapping write and link
costs LINKS, never TEXT. `_autolink` re-reads the page from disk rather than working from
a snapshot, so a pass that starts before a later edit picks that edit up. The one real
race is two writers reaching their final write together, and an edit's own
`_atomic_write` is last — so the loser is the link pass."* Both halves are wrong in the
same way. `_autolink` re-reads at the START and then spends up to ninety seconds working
from exactly the snapshot that sentence denies; and the edit's write is last only when the
link pass is quick, so on the one page where the pass is slow the LINK PASS writes last,
every time. The conclusion is now true because `expect=` makes it true, not because the
ordering was ever favourable.

**Coalesced per page rather than locked, and the rejected design is the instructive one.**
A lock around the link alone is unsound — a later edit could write between the pass's read
and its write. A lock around *write and link together* is sound and **buys nothing**: a
cleanup client edits one page repeatedly, so call N+1 would block for the ninety seconds of
call N's link and the stall would simply move. Coalescing fits what the client actually
does: a request arriving while a pass runs marks that page dirty and the running pass goes
round once more, so one page has at most one thread however many edits arrive.

Four things it has to get right, each with its own mutation:

- **The marker release is the risky half, not the guard.** Leave `rel` in `_link_pending`
  and `_spawn_autolink` never starts another pass for that page, so it silently stops being
  linked for the life of the process — the leaked-dedupe-key failure the job queue already
  documents, where a leak makes an article permanently un-wikifiable. It is popped in a
  `finally`, and the worker catches broadly and calls `log.exception`: a dead worker that
  left its marker looks exactly like a running one, which is this file's oldest shape.
- **Thread-local, and deliberately not on `_tl`.** `/api/mcp/replace` calls
  `init_session()` *inside* the request, which resets that — so a scope kept there would be
  dropped half way through and the link would run inline after all, restoring the exact
  stall. `title_map_sweep()` is separate for the same reason.
- **The thread is NAMED** so a test can join it, and the join runs before the temp wiki's
  globals are restored. A backgrounded pass outliving its `TempWiki` resolves `wiki/…`
  against the real tree and writes into the repository, and the harness compares on exit,
  which is too late — the `_BEACON_THREAD` lesson exactly.
- **The call sites are tested**, because this is the shape that un-applies itself: this
  file already records that reverting the scoped `heal_pages(only=…)` call site **broke
  nothing**, the result being identical and only the cost differing. Mutations strip
  `deferred_autolink()` from `/api/mcp/replace` and `_spawn_autolink` from
  `/api/mcp/write`, and both are caught.

**Scope, stated so it is not mistaken for more:** only the two MCP write routes defer. An
ingest keeps linking inline, because nobody is holding a connection open for it and the
page on disk should never be in the unlinked state while a session is still writing to it —
which is `_autolink_now`'s whole reason for existing. What is given up is that a link pass
losing a race is not retried automatically; the page keeps its text and the next write or a
relink puts the links back.

**A slow link pass laid a stale copy of a page over every edit that landed during it**
(`_atomic_write`'s `expect=`, `StaleWriteError`, `_page_write_lock`, `_mark_link_dirty`).
Reported mid-cleanup on a 500,000-character `donald-trump.md`: *"of the 27 writes I just
made, 13 stuck and 14 were silently undone. Every one reported success… The Iran section is
byte-identical to before, even though the tool said it replaced 225 characters with 545…
The page size sometimes goes UP after a deletion."*

**The client's diagnosis was a second worker holding a cached copy — close, and wrong in
the detail that mattered.** The server is ONE process (`app.run(threaded=True)`) with no
page cache; the second writer was the deferred autolink thread this file had just argued
was safe. **Every writer here is a read-modify-write of the WHOLE page**, and `_autolink`
reads at the top and writes at the bottom, ninety seconds later against 22,174 titles. Any
`replace_passage` landing in between was overwritten by the pre-edit text, newly linked.

That accounts for all three symptoms exactly, which is what made it the right diagnosis
rather than a plausible one: the edit reverts; the tool's report of it was TRUE when made,
because the write really did land and was undone afterwards; and a **deletion makes the
page bigger**, because the deleted text comes back with links added. The scatter the
reporter noticed — failures spread through the writes rather than grouped at one moment —
is the signature of a ninety-second window against calls arriving every few seconds, not of
one bad event.

**Deferral is what exposed it, and the inline pass was the only thing protecting the text.**
A single client is serial, so while the link ran inside the request the next call could not
begin. Making it a background thread removed that serialization and nothing replaced it —
so this is a regression from the commit that sped the route up, and the speed-up itself was
right.

`expect=` is a compare-and-swap at the one write chokepoint: pass the exact text the new
content was built from, and the write is refused with `StaleWriteError` if the file no
longer says that. Five decisions:

- **The comparison and the rename happen under a per-page lock.** Without it a CAS narrows
  the window rather than closing it, which is the kind of fix that makes a bug rarer and
  therefore harder to report. `_write_locks` entries are never popped — two threads holding
  two different locks for one file is no lock at all, and a lock is ~100 bytes against
  22,000 pages.
- **Omitting `expect` stays last-write-wins, deliberately.** A revert, a create and a
  frontmatter-only field edit that re-reads immediately before writing are not rebuilding
  the page from an earlier read, and making them CAS would refuse writes that are safe.
  The rule is *pass `expect` when there is a gap between your read and your write*.
- **A refused write records no revision.** `_snapshot_version` runs inside the write, so
  the CAS fires before it — otherwise page history fills with revisions for writes that
  never landed, and the one store that can recover a lost edit becomes the thing burying
  it.
- **A lost race inside a DEFERRED pass is retried, not dropped.** `_mark_link_dirty` sets
  the coalescing flag the worker already reads, so the pass goes round again from the fresh
  text and the links arrive. An INLINE pass has no worker to ask: the page then keeps its
  text and waits for the next write or a relink, which is the stated trade and the cheap
  direction to be wrong in.
- **`replace_text` CASes too**, although its window is microseconds rather than ninety
  seconds — which is why it was never the reported symptom. It rebuilds the whole page from
  offsets into its own read, so if anything wrote in between those offsets describe a
  different file. Its refusal says **nothing was written and nothing was lost** and tells
  the caller to re-read, because a client that cannot tell a refusal from a partial write
  will retry and delete a second paragraph.

**Stated limit, because it is the one thing this does not fix:** the lock is per-PROCESS,
so `relink.py` in its own process is still a genuine second writer. The CAS helps there —
it compares the bytes on disk — but two processes can interleave between the compare and
the rename. That window is microseconds against the ninety seconds just closed, and this
file already records that a two-writer wiki *"is exactly what the autolinker's cache
invalidation assumes is not true"*; a whole-wiki relink beside live editing is unsafe for
reasons that predate this.

**The fingerprint in page history** is what confirms it on a live page, and is worth knowing
for the next report: the deferred pass stamps `__relink` (via `deferred_autolink()`) or
`__mcp-rewrite`, so a page losing writes this way shows those revisions interleaved with the
client's own, each one restoring text the revision below it removed.

**Two fixture faults in the test module, and the first was caught by the fixture's own
guard** — `_link_with_edit_midway` asserts it actually reached its hook, and it had not,
because the page body named no other page so no title was ever a candidate. The second
needed the assertion to catch it: fixing the body changed the string the test then tried to
replace, so the "edit" landing mid-pass was a no-op and the page came back stale-linked
looking exactly like the bug. *A fixture that cannot reach the code it names proves
nothing*, for the seventh time in this file — and this time the repair for the first fault
caused the second.

**Reading one section of a source page was refused as if it were a write**
(`_section_guard`'s `for_write`). Reported mid-cleanup with six paths and the exact text:
*"refused — wiki/sources/ pages are immutable… Put the information on the relevant entity or
concept page instead"* — answering a question nobody asked, since nothing was being written.
Reproduced in one call before the report's detail arrived. `_section_guard` is shared by
`read_section`, `update_section` and `append_section`, and applied `immutable_page_reason` to
all three; its own containment message said a page "can be **edited**". So `read_file`
returned the page in full while `read_section` refused it, and the workaround was reading
from the top with an offset — more rounds for the same bytes.

**This is the Edit-button fix's shape arriving inverted.** There a write rule was MISSING
from one of its doors; here it is PRESENT on a door that is not a write. And it was not
merely a nuisance: `which_source`'s third route reads those very `## Claims`, so the bug
blocked the provenance workflow being built in the same change. `for_write` defaults to
`True`, so the two write callers keep the strict behaviour untouched and a section tool added
later is strict until it says otherwise — the failure direction that costs a refusal rather
than a bad write. Both halves are pinned, because the obvious fix breaks the other one.

**Seven tier pins failed again and were updated rather than loosened**, which is now the
routine cost of adding a tool: two tool-name sets, two counts in a log assertion, and
`NoSecondWriterTest`'s argument table — the last of which asserts its own coverage
(`set(args) == {tool names}`), so a tool cannot be added without being driven. That
assertion earned its keep twice in this change.

**Nothing bounded how big ONE section gets, and past a point growth was the only legal
operation** (`_section_ratchet_refusal`, `_append_section`'s existing-section branch).
Reported from a live `donald-trump.md`: 500,000 characters, 731 sources, 2,351 links, with
*"Key Policies & Actions (2026)"* at 148,000 and *"Second Presidential Term"* at 94,000 —
**73% of the page in two sections**, each a pile of bolded one-paragraph news items in no
order, plus a 35,000-character Overview running 87 mostly-dated sentences.

**Two guards covered growth and the third case had none:**

| growth | guard |
|---|---|
| new sections per page per session | `_new_section_budget` — the third is refused |
| a **summary** section accreting dated news | `_accreted_dated_sentences` |
| an **ordinary named** section growing | **nothing** |

`_append_section` had no size check at all on its existing-section branch, so neither
guard could fire: no new section was being created, and neither pile is a summary section.
Every individual write was a small, legal addition to a section that permits additions.

**The cap is not a size limit, it is the RATCHET condition stated as a precondition.**
This file already documented the trap from the other side: past the rewrite budget
`update_section` refuses the shrink, `allow_shrink` needs the section re-emitted whole and
it exceeds the output budget, `update_file` is steered to the section tools far below that
size — **and `append_section` still works.** So the guards did not merely fail to stop
this; past a certain size they made growth the *only* legal operation, and `page_report`'s
RATCHET check already said such a section **cannot be repaired by the agent at any cost**.
The invariant that keeps the repair reachable is therefore the one to enforce: *a section
must stay rewritable by the tools that maintain it.* The threshold is `_section_rewritable`
— the same rule three other places already ask — rather than a fourth constant to drift,
so it scales with the CALLER's budget like the rest of them.

**Only the append path is capped, and `update_section` deliberately is not.** A write that
lands over the cap by the update path is usually the REPAIR rather than the damage:
consolidating 148,000 characters down to 40,000 is exactly the move this exists to make
possible, and refusing it would block the fix while leaving the pile. That path is also
self-limiting in a way appending is not — it re-emits the whole section, so it is bounded
by the output budget at roughly twice the cap, and it is one deliberate write rather than
accretion thirty ingests deep. A test pins that asymmetry, because capping both looks more
complete and is worse.

**Principle 4, with a wrinkle worth keeping: the worst case here is a refusal with no legal
move at all**, since the section cannot be rewritten either. `add_timeline_entry` is named
FIRST when the page has a Timeline, because it is the one tool here **not bounded by the
model's output budget** — it re-sorts and re-renders the section in Python, so it keeps
working at any size. Then a page of the subject's own, with the discriminator the model
actually needs (*is this page the SUBJECT of what happened or a PARTICIPANT in it?*), then
a smaller existing section. Links are discounted via `_unlinked_len`, like every other size
guard here, because the page is autolinked and the agent writes plain prose.

**Two fixture faults, and the second is this file's oldest trap in a new place.** The
links-are-discounted test padded with `[Acme Corporation of America](…)` — whose DISPLAY
TEXT is real prose and counts, so the fixture exceeded the cap on unlinked length too and
proved nothing; it needs short display text and long URLs to separate raw bytes from
discounted ones. And the test that follows the refusal's instructions set
`_ctx().current_source_page` where the guard reads `_current_source_page`, so it created an
unused attribute and left the guard seeing nothing — **a fixture that cannot reach the code
it names**. That test matters more than the others: where a refusal names a call, following
its instructions and asserting they succeed is the only version of the assertion that
proves the move is reachable.

**`write_page` could not create, so a page could be found too big and not split**
(`/api/mcp/curate/create`, `create_page`). Reported by a cleanup client looking at a
500,000-character `donald-trump.md` — two sections holding 73% of it, both past the
rewrite budget: *"write_page can't create new ones; it refuses a path that doesn't exist…
or I can only move material to pages that already exist."* True and deliberate —
`_mcp_write_target` answers 404 on a missing file, because a whole-page rewrite of nothing
is not a rewrite. But **RATCHET's own stated repair is splitting the section into its own
page**, and that was unreachable from the tier meant to perform it.

**CURATE tier, by the write tier's own test.** That tier is "touches ONE page and is
revertable from that page's history", and a create fails the second half: a page that did
not exist has no prior version, so `/wiki/<path>/history` cannot undo it — reversing one
means `merge_pages` or `rename_page`, both curate. It is also wiki-wide in the sense a
rename is: the new title enters the autolinker's map and every page naming it links there
from the next relink.

**It does not expose `create_file`.** That tool belongs to an ingest folding in a source —
it demands a source page first, derives `raw_source`, and enforces the heading rules
against a model composing blind over a forty-minute unattended run; `done()`'s completeness
guards would refuse a curation call outright. So this is the editor's shape, like
`/api/mcp/write`: containment, slug, `immutable_page_reason`, truncation — and nothing from
the accretion machinery, for the same reason the write tier drops it.

**The frontmatter is built server-side**, the one place this differs from `write_page`
taking a whole document. `created`/`updated` must be real dates; `type` comes from the
directory, which `heal_pages` repairs from anyway, so a client-set one is only drift
waiting to be corrected; and `sources:` starts empty because a topic page split off
another has no source of its own until an ingest cites it. `content` is therefore the
BODY, and `ensure_h1` adds the page's own heading. The index is deliberately **not**
rebuilt — `_rebuild_index` reads every page, and a twenty-page split would pay that twenty
times for something the next ingest or restart does anyway.

**The harness caught it writing into the REAL wiki, and the reason generalises.**
`serve.py` does `from agent import REPO_ROOT, WIKI_DIR`, binding the VALUE, so `TempWiki`'s
rebind is invisible to it — every MCP test module rebinds those three by hand. What is new
is the failure DIRECTION: `read`, `write` and `replace` all require an existing file, so a
stale root makes them 404 harmlessly; **a create has no such precondition and writes the
page into whatever tree the stale root names.** The guards next door fail closed and this
one fails open. Moot in production, where nothing rebinds them, and the reason the check
matters more here than anywhere else in the file.

Two ordinary faults on the way, both worth the shape rather than the detail. Four
`agent.x` references — the documented `NameError`, since `serve.py` has no module-level
`import agent`; fixed by adding the names to the import list, which is safe for these
three because a compiled regex and two constant tables are not paths the harness rebinds.
And an edit that spliced a method definition into the middle of `setUp`, so the key patch
silently moved into the cleanup and every auth test answered 501: **a test that fails with
the wrong status code is worth reading as a fixture fault before a code one.**

Three tool-set pins failed and were UPDATED rather than loosened (`CURATE_ONLY`, the
"8 tools" log assertion, `CurateToolGatingTest`). They exist to record the tier, so a
suite still asserting the old one is worse than no assertion.

**Three test faults, and the middle one is the one to remember.** A fixture used `PG&E`
beside the full name and found no duplicate group, which is correct — `_norm_title_key`
gives `pg and e` against `pacific gas and electric`, and the initialism is
`_initialism_match`'s job; the three spellings that DO collide are the Company/Co./bare
forms. A rename assertion pinned the written path `united-airlines.md` while the repoint
emits `../entities/united-airlines.md` — valid, the original script's own formula, and this
file's stated convention — so it resolves the target now instead of matching a spelling.

And **a spy replaced a grep and was VACUOUS.** `test_rename_page_cli` runs the real script
against a `tools/` COPIED into a temp directory, because `REPO_ROOT` comes from the
script's own location — so `import agent` in that test reaches the repository's module, not
the copy the subprocess runs, and patching it observes nothing. The spy reported zero calls
and **would have passed on any code at all**. Behaviour cannot be observed in-process from
a subprocess fixture; the structural claim, pointed at the file that now holds the code, is
what is checkable there, with the behavioural half going through the real CLI. The general
form: **moving code moves every assertion that names its location**, and swapping grep for
a spy only helps when the spy can reach the code that runs.

### Reading this wiki's names out of somebody else's prose

**`POST /api/lookup` answers "what do I already know about the things in this email?"**
(`lookup_text`, `_lookup_canon`, `api.lookup_key`). Asked after a Gmail sidebar was built
for another app: *"Would it make sense to do something like that for lobotomy... What
features would be cool and useful?"*

**The obvious feature needed no code, which is why it is not this one.** Saving an email to
the reading list is `/api/push`, which already takes `content`, `title`, `author` and a
`source` field that exists to name the calling app — so a Gmail add-on is a client of a
route that has been there for months. And `/api/inbound-email` means forwarding already
works with no add-on at all. **A sixth door into the reading list is the one thing not to
build**: this file's own entry records four defects that existed only because five doors
each had their own copy of the capture.

What nothing here could answer is the inverse of `search_wiki`. That takes a query somebody
composed; this takes prose nobody wrote for the wiki — an email, a message, a draft — and
reports which pages it is **already about**. A wiki of 22,000 pages knows the people and
organisations in your mail, and had no way to say so.

**It reuses the autolinker's matching rather than implementing a second one, and that is
the design rather than a shortcut.** The most-repeated bug in this file is two readers of
one thing drifting — three readers of a lookup list, two readers of what a heading IS — and
"does this name appear in this prose" is precisely what `_build_title_regex` answers. Four
things come free, and the last matters most here:

- The title map, sorted longest-first, so "Donald Trump" beats "Trump" for the same reason
  a link does.
- Aliases, because they are in that map.
- `_esc_flex`: a curly apostrophe, an accented letter and an optional comma all match
  exactly as they do when a link is written.
- **Group 1.** A mail body is mostly tracking URLs, and `_BARE_URL` consumes them before
  the title group is tried — so a page called "Meta" is not reported because a link path
  contained `/meta/`. A hand-written matcher would have had that bug on day one, and it is
  the same bug `_MANGLED_URL_RE` exists to clean up after.

**The benchmark stopped this shipping broken, and the way it was wrong is the finding.**
Measured on a single-vocabulary fixture — titles and prose from one word list, which this
file records five times as the only fixture that reaches this code — a 300-word email left
**1,411 of 1,411 titles surviving the token prefilter**, because a short text of shared
vocabulary contains every token there is. Compiling a pattern per survivor cost **15.1s at
2,000 pages and 50.6s at 8,000**.

**The token prefilter's weakness IS a short text, and the autolinker's own answer does not
transfer.** `_autolink` meets this with a per-LINE gate, which has no meaning for one
unstructured text. So the gate is the phrase itself: a title cannot match unless its words
appear **in order**, and on a canonical form that is a substring test with no regex at all.

    pages    survivors   confirmed   cold      warm
    2,000        1,411         129   15074ms -> 438ms    (34x)
    8,000        4,638         266   50619ms -> 1043ms   (49x)
    22,000      10,256         325             1418ms    (149ms warm)

Three things the canonical form has to get right, each a silent missing match if wrong:

- **Whitespace is collapsed**, because `_title_alts` joins a title's words with `\s+` and an
  email is hard-wrapped. Without it a gate looking for "donald trump" rejects a line ending
  in "Donald" and the match is simply gone.
- **The comma comes off BOTH sides.** Dropping it from the text is the direction
  `_FLEX_CHARS[","]` deliberately refuses — "Smith, Johnson" must not match a title "Smith
  Johnson" — and it is sound here *because this is a gate*: a false positive is handed to
  the real regex, which refuses it, so only a false NEGATIVE could lose a match.
- **The flex families are DERIVED from `_FLEX_GROUPS`**, not listed, so the next character
  family added to the matcher is covered with no code. `_FLEX_FAMILIES`' own reasoning.

*Stated limit:* the canonical form carries no markdown, so a title one of whose words is
already a link in the submitted text is not found. This route reads prose nobody wrote for
the wiki, where that cannot arise; `_title_upgrade_re` is what handles it on a wiki page.
**The gate's PRESENCE cannot be mutation-tested** — removing it makes the endpoint slower
and not wrong, the fourth guard in this file with that property — so the mutations break its
CORRECTNESS instead, and the saving is asserted by counting compiled patterns, never by
timing.

**One genuinely new rule, and it is `bleeding_titles.py`'s finding rather than an
invention.** A single-word title matched in lowercase is not a mention: the wiki reports on
itself, because a proper noun is written capitalised and a common noun is not. "we need more
power" must not return the Power page; "Trump said" must return Trump. A multi-word title
needs no such test — "donald trump" in a hurried email is unambiguous, and requiring a
capital there would lose real matches. `no_autolink` pages are skipped outright, since that
flag means the title bleeds onto ordinary prose and a lookup over an email is that problem
in its purest form; it stays in the title map for `lookup_titles`, which needs it to prevent
duplicate pages — a different consumer with the opposite need. *Stated limit:* a capital by
POSITION still matches, so "Power outages again" does. Narrowing to mid-sentence capitals,
which is what `bleeding_titles.py` does over a whole wiki, would drop a newsletter's
headlines — the commonest thing anybody will paste in here.

**`lookup_key` is a THIRD read credential, and the property it protects is that the answer
contains no page body.** Titles, paths, types and the one descriptive line `first_desc_line`
already gives the index and the hovercards — hoisted for exactly this reason, so three views
cannot describe a page three ways. That is what makes it safe to paste into something you do
not run yourself, such as a Gmail add-on's script properties, where `mcp_key` would hand
that script read access to 22,000 pages. The result's field set is pinned by a test, because
a field added later without thinking is how a body starts leaking one key at a time.

The hierarchy runs one way: `mcp_key` and `curate_key` satisfy it, since both can already
read every page and refusing them would be a route answering `501` to a credential strictly
more powerful than the one it wants — the advertised-but-always-refusing failure this file
already records. **`push_key` does not, and a mutation says so**: it rides on a phone and in
a browser bookmark and can only add a reading-list item, so widening it is a decision rather
than a convenience. GET is not offered, deliberately: a mail body belongs in a request body,
not in a query string that lands in nginx's access log, in `Referer` headers and in this
server's own slow-request line. The call is logged like an MCP call and for the same reason,
with the text's SIZE and never its content — it is somebody's mail.

**Two bugs found on the way, neither in the feature.** The settings page's JS resolved a key
to its DOM with `const curate = which === 'curate_key'` — correct for exactly two keys, and
for any third name it resolved to the **MCP key's own element ids**, so generating a lookup
key would have overwritten the connector header with it and said nothing. One table keyed by
credential now, each naming its own panel and bearer block, because `mcp_key` renders two
code blocks and the others render one. And **a page's count double-counted its own names**:
two names for one page nest, so "Donald Trump said it, and Trump repeated it" reported three
mentions of a page the text names twice. A span wholly inside another span of the same page
is the same mention found again under a shorter name — the autolinker's longest-first
reasoning applied to counting instead of to linking. Found by a test, not by reading it.

**And the grep trap again, committed inside the test written to catch a different one.** The
assertion that the two-way boolean has not come back greps `settings.html` for
`which === 'curate_key'` — which appears in the comment ABOVE the new table, explaining the
bug. The test failed on correct code for describing what it forbids. It strips `//` comments
before looking now. Ninth occurrence in this file, and the first where the offending prose
was written in the same commit as the test.

### Reorganizing a page

`update_section` refuses a rewrite that cuts a section by more than 40% (`_old_cmp >= 800
and _new_cmp < _old_cmp * 0.6`), because that is what an ingest looks like when it runs
out of output budget and silently condenses a page instead of failing. But consolidating a
page *is* shrinkage — moving a duplicated point out of one section makes it smaller — so
`allow_shrink=true` is the deliberate opt-out, and both refusals name it. It exempts that
one check and nothing else: read-before-write and the heading rules still apply.

Without it there was no route at all on a large page: the section tools could not shrink,
and `update_file` is steered away above half the output budget. `LOBOTOMY.md` section 6b
is the workflow — read every section involved, plan the whole move, **write the
destination first and confirm it**, then shrink the source.

### Unfolding events and timelines

An event that arrives across several sources (an outbreak, an election, a trial) gets its
own entity page, with `## Overview` as the current state (replaced each visit) and
`## Timeline` as the record. `add_timeline_entry(path, date, text)` **inserts in
chronological position rather than appending**, because sources are not ingested in the
order events happened. It accepts partial dates (`2026-03`, `2026`), refuses future dates
and duplicates, and re-sorts the whole section on every insert, so a timeline that is
already out of order heals on the next write.

**Reading a timeline bullet and writing one are different jobs.** `_render_timeline`
emits exactly one shape; `_TL_BULLET_RE` accepts every shape a hand-written timeline
arrives in — bold date or bare, em dash, en dash, hyphen or colon — because anything it
does not match is filed as prose, and an unrecognised entry goes not merely unsorted but
*undeduplicated*. That is what produced a page carrying eight bullets for four events:
`create_file` writes a whole page in one call, so a page about an unfolding event is born
with a hand-written timeline before the tool has anything to add to; the tool did not
recognise those bullets, kept them above its own list, and wrote every one of the same
facts again underneath. `LOBOTOMY.md` does say the Timeline is never maintained by hand,
but a rule the model has no way to obey at `create_file` time is not worth a refusal —
principle 1 — so `normalize_timeline()` absorbs the hand-written form on every write path
and in `heal_pages`. The date is matched with `(?![-\d])` so the engine cannot backtrack
`2026-09-12` to `2026-09` and read `-12` as the separator.

**A span of days is one of those shapes, and it was missing.** Reported on a page with a
SINGLE source, so none of the multi-source paths were involved: `create_file` wrote
`- 2026-10-01 to 2026-10-02: Darya Shipilova dies…`, no shape matched a date RANGE, and the
documented consequence followed exactly — filed as prose, kept ABOVE the list, out of
chronological order, with a blank line after it, and exempt from deduplication. A source
that will not say which of two days an event fell on says so, so this is ordinary input.

**The span is preserved, not flattened to its first day.** "died on the 1st" and "died on
the 1st or 2nd" are different claims, and dropping the second date would be the tool
inventing a precision the source declined to give. `_tl_start` is what sorting, the
future check and the duplicate check all key on, so a span cannot sort or validate by its
tail; `_tl_date_text` folds to/through/until/–/—/- to one stored form, or one event sits on
the page under two different-looking dates. A plain hyphen is safe as a range separator
even though it is also the text separator, because the range alternative only matches when
a DATE follows it AND a separator follows that date — so `- **2026-09-25** - A technician…`
still takes the hyphen as its separator, and `- 1999 - 2001 saw a decline` still stays
prose.

`add_timeline_entry` accepts a span too, and that is not scope creep: the normalizer writes
one onto the page, so a tool refusing the shape would leave no way to edit what every write
path produces (principle 4). Its refusal names the span form, and **both ends are checked
against today** — the end is the half that can be in the future.

**Stated gap:** a span and a single date inside it are different date strings, so
`_tl_dedupe` does not treat `2026-10-01` and `2026-10-01 to 2026-10-02` as one event.
Widening "same date" to "overlapping span" would make `2026` overlap every entry in that
year, and there is no observed failure to justify that.

Duplicates are decided by `_tl_dedupe`, shared by the tool and the normalizer so they
cannot disagree about what counts as a restatement. Exact-text comparison was not enough:
two sources wording one event differently produced two entries, and one page carried the
same death three times. The rule is deliberately narrow — same date, and every meaningful
word of one entry already present in the other — and the *longer* wording wins, in the
shorter one's position. Two entries that each contribute a word the other lacks are two
events on one day and both stay. Because a fuller wording *replaces* what it absorbs, the
list can stay the same length while the page changes, so "already there" is decided by
comparing what the section will say, never by counting entries.

`normalize_timeline` must be idempotent: `heal_pages` runs at startup and after every
ingest, and a normalizer that rewrote on every pass would fill page history with empty
revisions forever. A Timeline that is the page's last section is the case that breaks
this — watch the trailing blank line.

### Page version history

`_snapshot_version()` runs inside `_atomic_write` — the single chokepoint every wiki write
passes through — and copies the pre-write content to `wiki/.history/<relpath>/<microsecond
timestamp>.md` before the overwrite. Full copies, not diffs; stdlib only, no git. Capped at
`_HISTORY_KEEP` (50) revisions per page. It never raises: failing to record history must
not fail the write it protects.

Filenames use microsecond timestamps specifically so lexical sort is chronological — both
the history view and the pruning depend on that. An earlier collision-counter scheme was
wrong: after pruning removed the low numbers, the next write refilled the gap and a new
revision sorted as old.

Each revision is stamped with **why** it was written: `<ts>__ingest.md`, `__user-edit`,
`__relink`, `__revert`, `__heal`, `__merge`. The reason goes after the fixed-width
timestamp so lexical order stays chronological, which the history view and the pruning
both depend on. `write_reason("…")` scopes it to a block and restores the previous value —
never `set_write_reason` bare inside a pass, because `heal_pages` runs at startup and after
every ingest and a leaked reason would mislabel every write after it. `init_session()`
clears it, so a reason cannot survive into the next job. Revisions written before this
have no suffix and render without a label.

**The +/- counts are words, not lines.** Pages are written with unwrapped lines, so one
paragraph is one line: a whole paragraph rewritten reported `+1 −1`, and a regenerate was
indistinguishable from a typo fix. `_delta` diffs word lists with `SequenceMatcher`, which
is also why the numbers on existing rows changed when this shipped.

`page_history(p)` builds what the view shows and lives in `agent.py` rather than
`serve.py` so it is reachable without flask. **A row is a version, not a change** — which
is what the Compare button already assumes, since it diffs that version's content against
the current page. The storage makes this easy to get backwards: revision file `R_i` holds
the content as it was BEFORE the write at `T_i`, so `R_i`'s stamped reason describes the
write that **destroyed** that content, and `R_i`'s content is what the write at `T_{i-1}`
produced. Attaching `R_i`'s reason to `R_i`'s own row labels a version with the cause of
its own deletion and puts the newest write's label one row too low. Every version
therefore takes its timestamp and reason from the revision **below** it, and the newest
write's reason lands on the current page.

**The bottom row is one of two different things, and calling both "Earliest kept version —
origin unknown" was wrong.** Reported on a page one day old: *"why doesn't it know the
original story's origin? 'Earliest kept version' sounds fishy, when I know that was the
creation."* It was. That wording is only true once pruning has thrown older revisions away,
and the page had ONE revision on a store that keeps fifty. Below `_HISTORY_KEEP` nothing has
ever been pruned, so the oldest stored revision IS the content the page was created with,
and the page says when in its own `created:` — read from THAT revision's text, never from
the live page, or a later edit dates the row.

It can usually say what made it, too, which looks like a guess and is not. **A brand-new
page leaves no revision for its own creation** — `_snapshot_version` copies the content
being replaced and there is none — so the first revision on disk is the snapshot taken by
the autolink pass that runs inside the same `create_file` call and is stamped with it. When
that revision's tool is `create_file`, the write that destroyed the original content was
part of the call that wrote it, so its source and reason describe the creation as well. Any
other tool there says nothing about what came before it, and the row then carries its date
and nothing else.

`pruned` is deliberately the conservative half: `_HISTORY_KEEP` could have been raised after
a page was pruned at a lower cap, and nothing on disk can distinguish that — so the claim is
only made where the count is unambiguous. A genuinely pruned bottom row still says
`origin unknown` and carries no timestamp or counts rather than a guessed one.

**A second hole fell out of looking at it.** A page whose autolink pass finds nothing to
link has NO revisions at all — one version, ever — and that single row carried no date and
no origin whatsoever. It gets the `created:` date now; what wrote it was never recorded.

**`wiki/.history/` is inside `wiki/`, and every tool that walks the tree must exclude it.**
A revision is a record, never a link target, a page, or a search hit. Two ways this bites,
both found in `repair_links.py`: `rglob` matches **directories**, and a page deleted from
the wiki leaves `wiki/.history/entities/united.md/` behind — a directory carrying the
page's name — so a filename search "found" the deleted page and repaired every dead link
to point inside the history store. And at ~9,000 pages × 50 revisions the store holds a
few hundred thousand files, so a per-item walk over it turns a pass into a hang: a dry run
that takes 1.7s with `.history` excluded ran over two minutes without, on a tree a quarter
the size. `_wiki_pages()` in that file is the pattern — filter on `relative_to(HISTORY_DIR)`,
and match files, not paths.

**Each row also says what the write touched**, which is what the empty middle of the row
was for. Two halves, gathered in deliberately opposite ways:

- **Which sections changed** is *derived* from the same unified diff that produces the
  +/- counts, by mapping each changed line back to the heading above it. Derived rather
  than stored precisely so it works on the revisions already on disk — a stored field
  would only ever have described writes made after it shipped. Frontmatter is excluded:
  `updated:` moves on every write and would put the same useless word on every row, and
  the H1 is not a section, so a title fix reports nothing rather than the page's own name.
- **Which tool wrote it** is stored too, as a fourth part. "ingest" says a source was
  folded in; it does not say whether that was a whole-page regenerate (`update_file`,
  labelled **rewrite** and highlighted) or a one-line fix, and those are very different
  things to find in fifty rows. `_call_tool()` scopes it around the whole dispatch — both
  agent loops go through that one helper, because when each had its own copy only one of
  them was wrapped, and which loop served the request decided whether the row could say
  anything at all.
- **Which source an ingest folded in** cannot be derived, so it is *stored*, as a third
  `__` part of the revision filename. **Store the whole slug** — a reading-list capture
  slugs to `https-www-nytimes-com-2026-09-23-world-canada-mark-carney-calls-trump-tariffs-a-rupture`,
  87 characters, and an earlier 72-char cap truncated it into something that named no
  file. Nothing failed: `serve.py` fell through to its "the source page is gone" branch
  and the row rendered as plain text, so the symptom was a link that was simply absent.
  `serve.py` also resolves a stored slug that is a unique prefix of one source page, which
  is what repairs the rows stamped while the cap was in place. `_current_source_page` is
  already on the session context at snapshot time, so nothing new is tracked. `_parse_revision_stem()` handles
  all three shapes — bare `<ts>`, `<ts>__<reason>`, `<ts>__<reason>__<source>` — and the
  timestamp is still the fixed-width prefix, so lexical order stays chronological. Only
  ingests carry one; claiming a relink sweep came "from" an article would be a confident
  lie. **Every slot before a filled one is written, with `-` as the placeholder** — skip an
  empty one and the later parts shift left, so a write with a tool and no reason parsed as
  reason `-`, source `update-file`, tool nothing. `serve.py` resolves the slug to the source page's title for display, falling back
  to the de-slugged text if that page has since been renamed or deleted.

Served by `/wiki/<path>/history` (list), `/wiki/<path>/history/<rev>` (unified diff via
stdlib `difflib`), and `/api/wiki/<path>/revert/<rev>`. Revert goes through `_atomic_write`,
so it snapshots the current content first and is itself undoable.

### Wiki page lifecycle

1. `create_file` / `update_file` / the section tools → write frontmatter + body; `sources:` is merged from disk plus the session's source page (never trusted from the LLM); `_inject_sources_section` renders the `## Sources` section; `_autolink_now` links the page
2. `done()` → `_post_process_session()` runs once: patches `sources:` on every touched page, autolinks them all, re-injects `## Sources`, rebuilds the index
3. Server lint checks run after `done()`; results visible at `/wiki/lint`

### `system_prompt()` and `LOBOTOMY.md`

`agent.py:system_prompt()` reads `LOBOTOMY.md` as the LLM's operating schema and appends a tool quick-reference table. The LLM operating instructions (ingest workflow, query workflow, page format, naming conventions, etc.) all live in `LOBOTOMY.md`, not here.

**A guard added in code needs a matching line in `LOBOTOMY.md`.** Discovering a rule by
refusal costs a round; reading it in the schema costs nothing.

## Key Conventions

- **`raw/` is immutable for the LLM** — code in `_update_file` blocks the LLM from writing outside `wiki/`. Raw source files live flat in `raw/` (no subdirectories). `serve.py` manages their lifecycle via `_mark_inbox_wikified`.
- **`wiki/log.md` is append-only** — written by `_auto_write_log_entry` at `done()`; `update_file` refuses it.
- **No `[[wikilink]]` syntax** — standard relative markdown links only.
- **`create_file` for new pages, `update_file` for existing ones** — `create_file` auto-fills `created`/`updated`; `update_file` restores system-owned fields (`created`, `raw_source`, `type`) from disk.
- **Headings are plain text.** No links in them, no heading repeating the page's own title, and no date used as a QUALIFIER on a standing topic (a trailing "(2026)" is dropped for you). A heading that OPENS with a year is a named event and is fine — "## 2026 Midterm Elections" beats "## Midterm Elections", which cannot hold two. What limits a page becoming a changelog of headings is the per-session budget, not the name: the third new section one session creates on one page is refused.
- **Every page opens with `# {title}`; sections are `##`.** `ensure_h1` adds the H1 in `create_file`, restores it in `update_file` and backfills it in `heal_pages` — it is derivable from `title:`, so it is filled in rather than demanded. The file carries it because the wiki must read correctly in any markdown viewer; `render_md` and `render_md_shareable` strip it because the web templates print the title themselves. Level-1 headings are skipped by `_page_section_names` and exempted by `_bad_headings`, so the H1 is not a section and never trips the title rule — but a *section* written as `# Overview` is then **invisible to every listing while still being readable and writable.** (This entry used to claim such a section "can never be read or edited by the section tools". Measured: `read_section` finds it and `update_section` rewrites it. The real failure is quieter and worse — it is missing from the `read_file` outline, from the "other sections on this page" hints and from `section_inventory.py`, and `_bad_headings` exempts it so nothing reports it, so the page holds content its own map denies.) `heal_pages` therefore demotes a stray level-1 heading to `##` via `demote_stray_h1s` — one right answer, so it is absorbed. It skips the first heading, which is the page's own H1, and skips fenced code blocks, where `#` is a shell comment and not a heading; an H1 repeating the page title is reported rather than demoted, since demoting it would manufacture a `## <page title>` the heading rules refuse. Observed on `artificial-intelligence.md`, which carried `# Applications` and `# Current Debates & Challenges`: asked to reorganize it, the model planned from an outline naming neither of the page's two largest sections.
- Internal wiki links use paths relative to the page's location: `../entities/foo.md` from `wiki/sources/`.
- File names: `lowercase-hyphenated-slugs.md`. Source slugs encode `{author-or-org}-{year}-{short-title}`.
- The `## Sources` section in entity/concept pages is auto-generated from frontmatter — never write it manually.

## Tests

```sh
python3 tests/run_all.py              # everything; exits non-zero on failure
python3 tests/run_all.py test_timeline  # one module
python3 tests/mutate.py               # break each guard, check a test notices
python3 tests/mutate.py read-before    # just the mutations whose name matches
```

`mutate.py` runs the entire suite once per mutation, so it takes minutes and gets slower
every time a test is added — each new test is paid ~78 times over. Start it in the
background and do something else; the pattern argument is there for when you only need the
one you just added.

`run_all.py` is stdlib `unittest` over `tests/` (repo root — the suite covers the
whole project, not just `tools/`), built on a `TempWiki` harness that
rebinds all four module globals, resets the thread-local session context, clears the
autolinker caches, and asserts its own isolation.

**That isolation claim was false, and a green suite was the proof of nothing.** The entry
check only proves `agent` SEES the temp tree; it cannot catch a module that captured a
path at import, because `from agent import RAW_DIR` binds the VALUE and the rebind is
invisible to it. `tools/add_story.py` did exactly that, wrote nine test stories into the
repo's real `raw/`, and a `git add -A` committed them. Nothing failed at any point.
`TempWiki` now snapshots `RAW_DIR` and `WIKI_DIR` on entry and raises on exit if either
changed, naming the files — which catches any module holding a captured path, not just
that one. It costs ~4ms across the whole suite, and it is restricted to those two globals:
`REPO_ROOT` is the whole checkout, whose `__pycache__` churns on every run, and
`HISTORY_DIR` is inside `WIKI_DIR` already.

`tests/test_no_data_files_committed.py` is the other half, because two independent failures
had to line up: the write, and nobody noticing the files in the commit. It allows only the
repo's skeleton — two `.gitkeep`s and the generated index/log/tasks pages — under `raw/`
and `wiki/`. **It matters beyond tidiness:** `deploy.sh --full` rsyncs `raw/`, so a
committed test story becomes a junk item in the reading list of a live server.

**Link-rewriting passes must skip `agent._GENERATED_PAGES`** (`index.md` anywhere,
`log.md`). `merge_page`, `rename_page.py` and `repair_links.py` share that one list so they
cannot drift. Two different reasons, and the log's is the serious one: patching `index.md`
is undone by `_rebuild_index` seconds later, but **repointing a link in `log.md` rewrites
what the log says happened** — the entry recording that an ingest created
`new-york-university-langone-health.md` would come to claim it created
`nyu-langone-health.md`, which it never did. A record edited to agree with the present is
not a record; the dead link is the true statement, and lint skips `log.md` so it costs
nothing. Neither file can be reverted either, since `_snapshot_version` skips both.
**The catch:** once a pass stops repointing `index.md` it *must* rebuild it, or it leaves
the dead link the repoint used to fix. `merge_page.py` already did; `rename_page.py` had to
start.

`run_all.py --failfast` stops at the first failure, and `mutate.py` passes it. That is
sound rather than a corner cut: the CAUGHT/MISSED verdict is the runner's exit code and
nothing else, so one red test is the entire answer and the other five hundred add no
information. A MISSED mutation still pays for the whole suite, because proving that nothing
objected means running everything. Measured on one mutation: 294 tests in 0.76s against
513 in 3.79s, same verdict. **Do not use `--failfast` for an ordinary run** — the count it
prints is the count it reached, not the count that exists, which is why the summary line
says so out loud when it stops early.

**`mutate.py` is the one that proves the suite works.** A green run says nothing on its
own: this disables one guard at a time and requires a test to go red for each. Every
mutation must report CAUGHT. Add one whenever you add a guard — if you cannot write a
mutation the suite catches, the guard is untested. It edits the file in place and restores
it, so do not run it anywhere near a live server. A mutation targets `agent.py` by default;
a fourth tuple element names another file (`"tools/repair_links.py"`), because the
maintenance tools carry guards too. **Every file a run touches is restored before the next
mutation is applied**, not just at the end — without that, mutations in different files
stack, and a guard whose removal nothing notices is reported CAUGHT on the strength of the
previous mutation's failures. That shipped briefly and inflated one result; a mutation
runner that lies about coverage is worse than not having one.

**Thirty-two of its anchors had stopped matching, and that was invisible by design**
(`tests/test_mutation_anchors.py`). A mutation whose `find` no longer appears is reported
STALE and the run exits 1 — **but only if somebody runs it to the end**, which takes many
minutes and gets slower with every test added, so in practice nobody does and the rot
accumulates silently. Twenty had rotted before this round and twelve more were added by
moving `rename_page.py`'s logic into `agent.py` and parameterising `/settings/mcp-key`;
every one is a guard that could have been deleted with nothing objecting and nothing
saying so.

**That is this file's oldest shape in a fourth disguise.** The chromium launcher whose
breakage made 65 tests SKIP; the module that could not import and was dropped from
discovery; the zero-match pattern that printed `0 caught, 0 missed` and exited 0. In each,
**the defect and its own symptom are the same thing**, and the only fix is to make the
silent case loud — here by checking it in *milliseconds on every ordinary run* rather than
in minutes on a run nobody starts. The new module asserts nothing about whether a guard is
CAUGHT, which still needs the real runner; it asserts the precondition for that verdict
meaning anything. It also pins two cheaper traps: a duplicate mutation name (the pattern
argument is a substring match, so one name would select two) and a mutation whose
replacement is textually identical to what it replaces — the no-op that reports MISSED and
means nothing.

The re-anchoring is worth reading for what it says about where code drifts: almost all of
it was a guard **moved** (into `agent.rename_page`, into `_capture_article` when the five
reading-list doors became one, into `_section_handback`) or a line **re-wrapped**, not a
guard removed. An anchor is a dependency on a spelling, and the spelling is the first
thing a refactor changes.

**Never run two `mutate.py` processes at once, and never edit a tool file while one is
running.** Each run snapshots every file it will touch at startup and restores from that
snapshot — so a second run, or your own edit, is silently reverted, and worse, one run's
restore can leave the *other* run's injected mutation applied. Observed: an interleaved
pair left `_WIKI_READ_LIMIT = 20_000_000` sitting in the working tree. Nothing failed
loudly; `read_file` simply stopped returning outlines and `update_file`'s coverage check
passed trivially, and the suite went from green to eleven failures with no edit to blame.
`git diff` on the tool files before committing is the check that catches it — the residue
is always a one-line change you did not write.

**`rename_page.py`'s logic now lives in `agent.rename_page`** — this entry used to say it
did not, and to recommend moving it, long after the curate tier had done exactly that. The
claim it made was the reason: nothing in-process could reach the script, which is how its
copy of the generated-pages bug went uncovered while `merge_page`'s was caught. That is
fixed; the script is a thin CLI.

What remains true is the FIXTURE, and why it is shaped the way it is.
`tests/test_rename_page_cli.py` runs the real script against a `tools/` copied into a temp
directory, since `REPO_ROOT` comes from the script's own location — so `import agent` in
the test reaches the repository's module and not the copy the subprocess runs. **A spy
planted there observes nothing and passes on any code at all**, which is recorded in the
curate-tier entry above; the behavioural half has to go through the real CLI, and only the
structural claim is checkable in-process.

*Left stale, an entry like this costs twice: the next reader either redoes finished work or
stops trusting the file.* This one was found by asking what else needed doing.

**`deploy.sh` stamps `.version` into the jail** (`git log -1`, written after the rsync)
and `serve.py` logs it at startup — `Lobotomy starting — version: <sha> <date> <subject>`.
The repo's `.git` is not shipped, so that file is the only way the server can say what
code it is running. Check it before concluding a fix did not work: twice now, behaviour
the logs showed as unfixed was simply not deployed yet.

`deploy.sh` excludes `tests/` from what it ships — tests belong where the code is
changed, and `mutate.py` must never sit beside a running server. It does not run them
either: deploy copies files and nothing else. Run the suite yourself before deploying.

`tests/test_template_js.py` parses every inline `<script>` in `tools/templates/` with
`node --check`, skipping when node is absent. The templates carry real logic the Python
suite cannot reach, and a syntax error there kills the whole block silently — the search
popup's keyboard navigation would just stop working with nothing in any log.

`docs/test-plan.md` is the spec the suite was built from; read it before adding a module.

## Config Structure

`config.json` (gitignored, copy from `config.json.example`):
```json
{
  "admin":  { "email": "...", "password": "..." },
  "server": { "host": "127.0.0.1", "port": 8080, "https": false, "base_url": "...",
              "gil_switch_interval": 0.0002 },
  "llm":    { "active": "gemini",
              "providers": { "gemini": { "api_key": "...", "model": "...",
                                         "fallback_models": ["..."] } },
              "max_retries": 6, "retry_poll_interval": 300, "daily_quota_poll_interval": 1800,
              "max_rpm": 15, "inter_request_delay": 5, "max_tokens": 16384 },
  "email":  { "resend_api_key": "...", "from_address": "..." }
}
```

`max_tokens` (default 16384) is also the model's output budget, and the write paths derive
a whole-page-rewrite threshold from it — a page whose rewrite would exceed roughly half the
budget is steered to the section tools, because the model silently condenses rather than
failing loudly when it runs out of room.

LLM providers use OpenAI-compatible APIs. The `agent.py:PROVIDERS` dict maps provider names to base URLs and default models. Provider config can also override `api_base` and `model` per-provider inside `config.json`.

**Model fallback on 429.** A provider block may list `fallback_models`. Because free-tier quotas are per-model, `_post_with_fallback()` treats a 429 as "this model is spent" rather than "the provider is down": it reissues the same request against the next model in the chain immediately, and only raises — handing control back to the existing two-phase backoff — once every model is rate limited. Only 429 walks the chain (`_LLMError.rate_limited`); 500s, timeouts and connection errors are provider-wide and would fail identically on every model, so they propagate at once. A rate-limited model goes into `_model_cooldowns` and is skipped until it lapses (`retry_after` or 60s; `daily_quota_poll_interval` when the body names a `PerDay` quota), which keeps later rounds from burning a wasted call on a model already known to be exhausted. Cooldowns are the only state — nothing is sticky, so the primary is retried first as soon as its window passes.

**The fallback warning names which quota and how long is left**, because "unavailable" is
one word for two situations that call for opposite responses. `max_rpm` throttles requests
per *minute*, so it is exactly what protects a per-minute limit — and it cannot preserve a
per-*day* quota at all, since that is a fixed count of requests: an hour at `max_rpm: 1`
spends precisely as much of a daily budget as an hour flat out. An observed ingest ran
every round on the fallback with the primary "unavailable" and nothing said whether the
deliberate one-request-per-minute pacing was buying anything. `_model_cooldowns` had
recorded both facts since fallback was added; the warning just never read them.

`max_rpm` is also the dominant term in ingest wall-clock, and that is a deliberate setting,
not a bug to fix: at `1` the gap between requests is a flat 60s against 3–5s of actual
work, so a 19-page ingest spends ~38 of its ~40 minutes asleep. Before proposing a change
there, check `_model_cooldown_left` in the log — if the primary is out on a per-day quota,
going faster costs nothing extra.
