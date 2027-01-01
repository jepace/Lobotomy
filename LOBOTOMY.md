# Lobotomy — Operating Schema

Read this file completely before doing anything else. It is the authoritative guide for every
operation in this knowledge base. If you are an LLM session that has just been oriented to this
repository, this file tells you everything you need to know to operate correctly.

> **Write plain text only.** Do not write any markdown links in page body text — not to other
> pages, not to URLs. External URLs belong only in `url:` frontmatter. The system handles
> all cross-referencing automatically. Any link you write will be stripped.

> **Always put a blank line before a bulleted or numbered list.** A list that follows a
> paragraph with no blank line between them does not render as a list — it renders as part
> of the paragraph. This applies to every `-` or `1.` list you write, in every section of
> every document. Get in the habit of adding the blank line as you type the list, not as
> an afterthought.

## 1. What This System Is

This is a **personal knowledge base maintained by LLMs**. It is not a RAG system. Sources are not
retrieved at query time — knowledge is synthesized at ingest time and written permanently into
structured documents.

Three layers:

| Layer | Location | Who writes it |
|-------|----------|---------------|
| Raw sources | `raw/` | You (the human) — immutable |
| Knowledge documents | `wiki/` | The LLM |
| This schema | `LOBOTOMY.md` | Defined once, evolved carefully |

Key invariants:
- **Raw sources are immutable.** The LLM reads `raw/` but never modifies or deletes anything there.
- **Every claim has a source.** Documents cite which raw source supports each claim.
- **Contradictions are surfaced, not resolved.** The LLM flags disagreements; the human decides.
- **Cold-start friendly.** A fresh LLM session can orient itself from this file alone.

---

## 2. Directory Structure

```
raw/                   Immutable source documents. Never modify anything here.
raw/index.md           Auto-generated index of all raw sources and their state.
raw/assets/            Binary attachments (images, PDFs) referenced by raw sources.

wiki/                  All LLM-generated content lives here.
wiki/index.md          Master catalog of every page, for humans browsing the wiki.
                       Auto-generated on every write — never edit or read it. It is far
                       too large for context; use `lookup_titles` to ask what exists.
wiki/sources/          One summary document per ingested source.
wiki/entities/         Concrete things: people, organizations, products, projects,
                       codebases, places, events, works, vehicles, named phenomena —
                       anything with a proper name that isn't an idea.
wiki/concepts/         Ideas, techniques, frameworks, algorithms, terms.
wiki/synthesis/        Cross-source analyses, comparisons, timelines, open questions.
```

---

## 3. Document Format

Every document (sources, entities, concepts, synthesis) uses this structure:

```markdown
---
title: "Human Readable Title"
type: source | entity | concept | synthesis
tags: [tag1, tag2]
created: YYYY-MM-DD
updated: YYYY-MM-DD
sources: ["sources/source-slug.md", "sources/other-slug.md"]
url: "https://original-article-url"   # source documents only; omit on all others
---

# Human Readable Title

## First Section

<!-- body content -->
```

**You do not have to write the `# ` line.** It is added for you from `title:`, and
corrected if it drifts — the wiki is plain markdown that has to read correctly in any
viewer, and a viewer that knows nothing about frontmatter would otherwise see a page with
no name on it. The web UI prints the title in its top bar and hides this line, so it is
never shown twice. Write the body starting at its first `## ` section; if you do include
the H1, make it match `title:` exactly.

**Every section is `## `.** `###` only for a genuine subsection inside one. A section
written as `# Overview` is **invisible to the page outline and to every section list** —
they skip level 1 — so nobody planning an edit can see that it exists, including you on a
later visit. (It remains readable and writable by name; the damage is that the page's own
map denies it.) `heal_pages` demotes such a heading to `##` when it finds one, but write it
correctly and nothing has to.

**Every list needs a blank line above it.** Each required section below (Summary, Claims,
Entities, etc.) typically opens with a paragraph and then a bulleted list — put a blank
line between them. Example:

```markdown
## Claims

The article reports several developments in the ongoing negotiations.

- First claim, bare text, no link
- Second claim
```

Not:

```markdown
## Claims

The article reports several developments in the ongoing negotiations.
- First claim, bare text, no link
- Second claim
```

The second form renders as a single run-on paragraph with literal `-` characters — no
bullets, no line breaks. This is the single most common formatting mistake — check for it
before every `create_file` or `update_file` call.

### Frontmatter field rules

| Field | Type | Rules |
|-------|------|-------|
| `title` | string (quoted) | Title-case, human readable |
| `type` | enum | One of: `source`, `entity`, `concept`, `synthesis`. **It must match the directory the page is in** — `entities/` is `entity`, `concepts/` is `concept`, and so on. The directory is authoritative: a page's links are all computed from it, so a startup repair heals the field from the directory and never the reverse. Do not change a `type:` to disagree with where the page lives. |
| `tags` | list of strings | lowercase, hyphenated, no spaces. Prefer tags from the list in the orientation message; introduce new tags only when no existing tag fits. **Plain double quotes only — never wrap a tag in backticks.** A tag is a string, not code: `` tags: ["a", `b`] `` is malformed. Written that way it is normalized on the way in rather than refused, but the tag list you are shown is the wiki's real vocabulary, so copy those names exactly as given. **A tag beginning with an underscore (`_todo`) is machinery, not a subject** — written by maintenance tools to mark pages needing human attention. Never invent one, never copy one onto another page, and never remove one you find: it is somebody's worklist. They are deliberately absent from the tag list you are shown, so if you can see one it is because it is already on a page you are reading. |
| `created` | YYYY-MM-DD | Date first created. **System-managed — never supply or modify.** |
| `updated` | YYYY-MM-DD | Date of most recent edit. Update on every write. |
| `sources` | list of strings | Paths from `wiki/` to supporting source documents. **System-managed — never supply or modify.** During an ingest you do not need to read these — the page body already synthesizes them. They are the reading list for the Regenerate Workflow (Section 6) only. |
| `url` | string (quoted) | Original article URL. Source documents only. **System-managed — never supply or modify.** |
| `raw_source` | string (quoted) | Repo-relative path to the raw inbox file. Source documents only. **System-managed — never supply or modify.** |
| `aliases` | list of strings | Extra names the autolinker should match and link to this page (e.g. common abbreviations or alternate spellings). Not set during ingest: a human or a curation client sets it with `set_page_fields`. Example: `aliases: ["FBI", "bureau"]` |
| `no_autolink` | boolean | If `true`, this page's title and aliases are excluded from the autolinker — bare occurrences of the title in other pages will not be linked here. Use for concept titles that are also common nouns. Not set during ingest: a human or a curation client sets it with `set_page_fields`. |
| `deprecated` | boolean | If `true`, the page is retired: it leaves the autolinker's title map and `lookup_titles` reports it as RETIRED rather than as a page to update. Not set during ingest: a human or a curation client sets it with `set_page_fields`. A true duplicate of another page is merged and deleted instead (`tools/merge_page.py`) — retiring one leaves its path occupied, so nothing can take the name. |

### Standard heading structures per document type

**Source document** (`wiki/sources/`):
- Summary
- Claims
- Entities
- Concepts
- Quotes
- Context

**Entity document** (`wiki/entities/`):
- Overview
- Background
- Key Works / Products *(people, organizations, projects)*
- Positions *(anyone who states views: policy stances, public statements, advocacy)*
- Contradictions *(if any)*
- Sources *(auto-generated — do not write)*

**The template is a starting point, not a description of any particular page.** A page
that has been updated for a year has headings of its own, and they are usually better ones
— assuming `## Overview` is where your material goes, on a page with a section named for
exactly your subject, is how a page gets worse one ingest at a time. `update_section` and
`append_section` both name the page's other sections in their replies, so you never have to
re-read a page to find out what it actually contains. Read that list before deciding.

These headings assume a person or organization. For an entity that is neither — a place,
an event, a signal, a vehicle, a work — keep Overview, Background, Contradictions and
Sources, and replace the middle sections with ones that actually fit the subject
(e.g. Location & Geography, Timeline, Technical Characteristics, Reception). Do not
force-fit a subject into headings built for someone else, and never drop a subject from
the wiki because the default template doesn't suit it.

**Event** (an entity page). Two kinds, and the second is the one that gets missed:

- **Unfolding** over weeks or months — an outbreak, an election, a trial, an investigation.
  Arrives across many sources, so Overview is revised and the Timeline accumulates.
- **A single incident** — a remark, a raid, a resignation, a crash, a verdict, an order
  signed. It happened once, on one day, and a source is usually about it rather than
  mentioning it. **It still gets a page**, for the same reason: the people and places in it
  already have pages of their own, and that is not where an account of what happened
  belongs. A Timeline here holds the reaction and consequences, which arrive later.
- Overview *(what the situation is **now** — rewritten each time, not appended to)*
- Timeline *(maintained by `add_timeline_entry`, never by hand)*
- Background *(what led up to it — this stops changing once written)*
- Contradictions *(if any)*
- Sources *(auto-generated — do not write)*

**A `## Timeline` is legal on any page type**, not just an entity page. A concept with a
history — a disease, a doctrine, a technique — accumulates one the same way, and
`add_timeline_entry` works there identically. The section is what makes a page a chronicle;
the page's type has nothing to do with it.

The division of labour matters: **Overview is the current state, Timeline is the record.**
A reader who wants to know where the outbreak stands reads the first and stops; a reader
who wants to know how it got there reads the second. Each new source revises Overview —
with `update_section`, replacing it, not adding to it — and adds one Timeline entry.

`add_timeline_entry(path, date, text)` takes the date of the **event**, not of the article
reporting it, and places the entry in chronological position itself. Sources arrive out of
order — a background piece read today may describe something from last month — so do not
try to find the insertion point, and do not use `append_section` on a Timeline. If the
source is vaguer than a day, pass `2026-03` or `2026`; if the source gives a span and will
not say which day — "she died on the 1st or 2nd" — pass `2026-10-01 to 2026-10-02` rather
than picking one; if it gives no date at all, the fact is not a timeline entry and belongs
in the prose of the section it concerns.

**Concept document** (`wiki/concepts/`):
- Definition
- How It Works
- Origins & History
- Applications
- Variants & Related Concepts
- Contradictions / Debates *(if any)*
- Sources *(auto-generated — do not write)*

**Synthesis document** (`wiki/synthesis/`):
- Question / Thesis
- Evidence For
- Evidence Against
- Open Questions
- Sources *(auto-generated — do not write)*

**Five of these rules are enforced, not suggested.** Every write tool refuses a page
that breaks them, so it costs a round-trip to discover them the hard way:

1. **Every entity page has `## Overview`; every concept page has `## Definition`.** The
   opener stays even when the rest of the template is replaced to fit the subject. It is
   the first thing any later read of the page — yours or a human's — looks at.
2. **No section named after its own page.** "## Cybersecurity" on the Cybersecurity page:
   the whole page is about that subject, so it cannot also be one section of itself. That
   text goes under Overview, or under a heading describing what it actually covers.
3. **No date used as a QUALIFIER on a standing heading.** "## Q3 2026 Results",
   "## Fiscal Challenges (2026)", "## Role and Context in 2026". A trailing date is
   dropped for you rather than refused, leaving "Fiscal Challenges" and "Role and
   Context" with the body untouched — write the standing name yourself and save the
   rewrite. The rename is skipped, and the write refused, when the page already has a
   section of that name: that is a merge, and the refusal names the section to merge into.

   **A year that is part of the event's NAME is fine, and is often the better name.**
   "## 2026 Midterm Elections", "## 2026 Senate Campaign", "## 2026 Outbreak" — a heading
   that opens with a year is naming one bounded thing, and it stays correct for ever
   because it carries the year. "Senate Campaign" cannot hold two campaigns, so dropping
   the year makes the page worse, not better. (This rule used to refuse these; it was a
   proxy for a problem it mostly could not see, and rule 3b is the real one.)

3b. **A third new section on one page in one session is refused.** Two is an article that
   genuinely opened a subject the page lacked; three from one article is a page becoming a
   changelog of headings — an observed ingest created **eleven** new sections on existing
   pages from a single article, and most of them had perfectly ordinary names. The second
   one warns you. When the budget is spent, the material goes in a section that already
   exists, into `add_timeline_entry`, or onto a page of its own — and the third is usually
   the right answer, since **a page is the only thing the autolinker can link**, so it is
   findable from everywhere it is mentioned for ever, while a section is remembered only
   where somebody put it.

   **And a section that has outgrown what any tool can rewrite cannot be appended to.**
   `append_section` is refused once a section's prose would pass about half your output
   budget. This is not a tidiness rule: past that size `update_section` refuses to shrink
   it, `allow_shrink` needs the whole section re-emitted and it will not fit, and
   `update_file` was steered away long before — so appending becomes the *only* legal
   operation and the section can never be consolidated again, by you or by any later
   ingest. An observed page reached 500,000 characters that way, with two sections holding
   73% of it, each a pile of one-paragraph news items. When you meet this refusal, do not
   retry it: the material belongs in `add_timeline_entry` if it is dated, on a page of its
   own if the page you are editing is a PARTICIPANT in the event rather than its SUBJECT,
   or in a smaller section that already covers it.

   **A heading that names recency is refused however few you have made**: "## Recent
   Developments", "## Latest News", "## Current Updates". It is worse than a dated
   heading, which at least records which year it froze at — a section called "Recent
   Developments" claims to be current forever, nothing revises it, and the next ingest
   adds its own news underneath. Name the *subject* of the material. A bare
   `## Controversies` or `## Events` is a subject and is perfectly fine; it is
   "Recent"/"Latest"/"Current"/"Ongoing" in front of it that makes a changelog.
4. **No markdown link in a heading.** `## Relation to [Christianity](../concepts/christianity.md)`.
   Headings are plain text. `read_section`, `update_section` and `append_section` all find
   a section by its heading text, so a link in one makes that section unreachable by name
   — and `append_section` then builds a *second* section beside it. Write
   `## Relation to Christianity`; the link belongs in the prose underneath, where you do
   not write it by hand either — the autolinker adds it.

5. **A summary section is rewritten, never appended to.** `## Overview` and
   `## Definition` say what the subject IS. They are not the place to put a fact that fits
   nowhere else on the page, and a sentence that opens by placing itself in time — "In
   August 2026, …", "As of October 2026, …" — is a news item, not a summary line. Adding
   one without revising the rest is refused.

   This is the rule that stops a broad standing page rotting. Each ingest has one fact
   about its own source, Overview is the section that accepts anything, and one appended
   sentence per visit is invisible at the time and ruinous after six:

       Florida is a U.S. state located in the southeastern region. In August 2026,
       housing market data showed typical home values at $375,470… In 2026, amid
       nationwide redistricting battles… As of October 2026, the state is also battling
       a significant dengue outbreak… In October 2026, state officials announced that
       Florida would discontinue the use of Flock Safety…

   Seven sentences, one paragraph, and only the first is about Florida. When your material
   fits no existing section, take these in order:

   - **One entry in an unfolding sequence → `add_timeline_entry(path, date, text)`.**
     Dated material is a timeline entry by default; the date in your own sentence is the
     signal.
   - **A story in its own right → a page of its own**, linked from here. Not only
     slow-burning events: a remark, a raid, a resignation, a verdict all qualify. Ask
     whether this page is the *subject* of what happened or a *participant* in it — if a
     participant, the event wants its own page, because a page is the only thing the
     autolinker can link and is therefore found everywhere it is mentioned.
   - **A standing feature of the subject the page has no section for → a new section**,
     `append_section(path, section='Housing Market', text=…)`, and the page gains a place
     that will still be right next year. **This is the last resort, not the first.** One
     article should not need several new sections: an observed ingest created eleven, with
     names like "Recent Developments" and "Political Treatment", and a page with a section
     per news item is the same pile in a different shape.

   Write any section longer than a few sentences as **more than one paragraph**. A blank
   line between them costs nothing and is the difference between a section a reader can
   scan and a wall.

The update tools apply 2, 3 and 4 only to headings your edit introduces, so a page that
already carries one stays editable — including by the edit that folds it away. Rule 5 is
likewise only about what your edit ADDS: a summary that is already a pile stays editable,
and the edit that rewrites it into shape is exactly the one to make.

---

## 4. Naming Conventions

- File names use `lowercase-hyphenated-slugs.md` — all lowercase, words separated by hyphens, no
  spaces, no special characters except hyphens.
- Examples: `attention-mechanism.md`, `yann-lecun.md`, `openai-2023-gpt4-technical-report.md`
- Source slugs encode author/org and year when available:
  `{author-or-org}-{year}-{short-title}.md`
- Never use: uppercase, underscores, dots (other than `.md`), parentheses, slashes in filenames.
- Page title is the Title Case human-readable version of the slug.

---

## 5. Ingest Workflow

**Trigger**: User says "ingest", "add this source", or points at a file in `raw/`.

All raw files live permanently in `raw/`. State (wikified, archived) is tracked in frontmatter — files never move.

Execute all steps in order. Do not skip any step.

### Look up once, in one call

Two different questions, two different tools. Confusing them wastes entire rounds:

- **"Does a page for X already exist?"** → `lookup_titles`. Pass **every** entity and
  concept name from the source in a **single** call and it tells you, for each one,
  whether a page exists and where. The answer is exact, covers the whole wiki, and
  includes aliases. **Do not use `search_wiki` for this**, and do not call
  `lookup_titles` once per name — batch them.

  The reply also lists **each existing page's sections**. Read them: that is where you
  decide which section your material belongs in, before you write it. **`## Overview` is a
  summary of the whole page, not the default destination** — a page with a section about
  the thing your source is about already has its answer, and putting it in Overview instead
  buries it and leaves the right section stale. The section tools will tell you a page's
  sections when they refuse a write, but by then you have already composed the text for the
  wrong one.
- **"Which pages mention X?"** → `search_wiki`. Full-text search cannot be answered by a
  title lookup, so this is what it is for.

The page catalog is *not* listed in "Current wiki state" — at several thousand pages it
is far too large to include. `lookup_titles` exists precisely so you never need it.

So: one `lookup_titles` call after Step 3, then act on the results. EXISTS → `read_file`
that path and `update_file` it. NO PAGE → `create_file`. Do not re-verify with a search;
the lookup is authoritative.

**A row marked `ALSO EXISTS, dated` is the one answer you still have to think about.**
The wiki legitimately holds both a general page and a page for a dated instance of it —
"Midterm Elections" and "2026 Midterm Elections", "Measles" and "2026 Irkutsk Measles
Outbreak". These are two subjects, not a duplicate: do not merge them and do not treat one
as a misspelling of the other. What happened, when, and what followed from it goes on the
DATED page; what the thing is in general, how it works and why it exists goes on the other
one. **The name on the source's list is not the answer** — a source writing "midterm
elections" about the 2026 results is still reporting the 2026 event, and filing it under
the general page is how that page becomes a pile of news about instances of itself.

**During ingest, `search_wiki` has exactly one legitimate use**: a name so ambiguous the
lookup could not settle it. Even then, **two searches per term maximum — the server refuses
the third.** If two searches find nothing, it does not exist: create the page and move on.
Never use search to re-check a lookup result, and never use it to hunt down a page's older
sources — an existing page is updated from what you already read, not rebuilt.

**The lookup replaces the search, not the work.** Answering "does it exist?" cheaply does
not mean skipping a page. Every entity and concept in the source still gets a page written
or updated in Steps 5 and 6 — you just reach it faster. An ingest that produces only a
source page has failed, and the server will refuse your `done()` call.

### Step 1 — Verify source location
The file must be in `raw/`. If the user gives pasted text, ask them to save it
to `raw/` first as a `.txt` or `.md` file.

### Step 2 — Read the source completely
Read the entire file before writing anything. If `read_file` returns a `[TRUNCATED …]`
notice, keep calling it with the offset it names until you reach the end of the file.

**If the request already contains the file inside a `<file path="...">` block, that IS the
source and this step is done.** Do not call `read_file` on it — you would be paying a
round-trip to fetch text you have already been given, and the copy in the request is
complete.

### Step 3 — Create a source summary document
**One source page per ingest, exactly.** Do not create source pages for URLs or articles mentioned inside the raw file — only for the raw file itself. Do not call `create_file` with `type: source` more than once per session. **Source pages are immutable after creation — never call `update_file` on a `wiki/sources/` page.**

**You get one shot.** The source page cannot be edited after it is written. Before calling `create_file`, re-read the raw source, gather all quotes, claims, entities, and concepts you intend to include, and write the complete, thorough document in a single call. A thin or incomplete source page is permanent.

Call `create_file` with:
- `path`: `wiki/sources/{source-slug}.md` — always a wiki/ path, never a URL
- `type`: `source`
- `body`: the content below (do not write frontmatter manually — `create_file` fills in dates automatically)

Required sections:
- **Summary**: 3–5 paragraphs synthesizing the source's main content and contribution
- **Claims**: bulleted list of factual or analytical claims from the source
- **Entities**: bulleted list of named things — people, orgs, products, projects, places,
  events, works, vehicles, named phenomena. Bare names only —
  meaning plain text, not a markdown link. **Write each name exactly as a human would read
  it aloud: natural spacing and capitalization, never a filename slug.** Write
  "Film Criticism", not "film-criticism". This list is permanent — the page it's on cannot
  be edited afterward — and it becomes the title of a page in Step 5, so get the form right
  the first time. **`create_file` checks this**: if most of the names in these two lists
  are all lowercase it refuses the page, because the list cannot be fixed later. A name
  that genuinely is lowercase ("bell hooks") is fine — the check only fires when the
  majority are. The check reads a numbered list, a table and bare lines as well as `- `
  bullets, so none of those is a way around it — but **write it as a plain `- ` bullet
  list, one name per row**, because that is the only shape the alphabetizer can reorder.

  **If the wiki already has a page for a name, use that page's title here, exactly.**
  Calling `lookup_titles` on your candidate names *before* you finalise this list is worth
  the round: it is how "Pacific Gas & Electric Co." stops being created alongside the
  existing "Pacific Gas and Electric Company". Two spellings of one subject means two
  half-filled pages, and nothing merges them afterwards.

  This list drives page creation in Step 5, so apply real judgement here — the bar is
  **central to the story**, not merely present in it.

  **The EVENT is an entity, and it is the one most often left off.** When a source reports
  that something *happened*, the thing that happened belongs on this list beside the people
  and places caught up in it. Not only slow-burning events like an outbreak or a trial — a
  single remark, a raid, a resignation, a crash, a verdict, an order signed. If the source
  is about an event, the event is the subject; Trump, Los Angeles and Iran are its
  participants.

  Leave the event off and the material has **nowhere to live**. It gets split into a
  sentence on each participant's page, which is how the most consequential claim in a
  source ends up as two hundred characters on a city page while the thing itself is
  recorded nowhere. Observed exactly that way: a president saying on the record that
  enemies should be allowed to destroy Los Angeles and San Diego produced a 224-character
  paragraph on `los-angeles.md`, a 222-character paragraph on `san-diego.md`, and no page.

  **A page is also the only thing this wiki can link.** The autolinker matches page titles,
  so a subject with a page is linked from every page that mentions it, in every future
  ingest, forever — and a subject with only a section is remembered in the one place
  somebody happened to put it. If a fact should be findable everywhere it is relevant, it
  needs a page; there is no other mechanism.

  Name the event the way a reader would refer to it, and note that **a page title may carry
  a date even though a section heading may not** — "2026 Irkutsk Plague Outbreak" is a fine
  page title. The no-dates rule in §3 is about headings *inside* a page, for a different
  reason: a section gets revised in place forever, whereas a page is about one thing that
  happened once.

  **What the source is ABOUT always goes on this list — no judgement call, no exceptions.**
  If the source is an encyclopedia entry, profile, or report on one subject, that subject
  is the single most important name here. This holds for any kind of subject, not just
  people: a radio signal, a company, a spacecraft, a piece of software, a place. Never
  omit the subject because it isn't a person and the wording below doesn't quite fit it.

  Beyond the subject, **include** an entity when the source makes substantive claims about
  it — what it did, what happened to it, what it is, its role in the events described.
  **Exclude**:
  - the article's byline or reporter — writing the piece is not the same as being a
    subject of it. A journalist who *is* the story's subject belongs on the list.
  - anyone quoted for reaction, explanation, or expert color, no matter how substantial
    the quote — a spokesperson explaining a decision, an analyst commenting on it, an
    official confirming a number. Being quoted well is not the same as being central.
  - names mentioned only in passing, with no claim attached
  - the publication or outlet, when it is only the venue this source appeared in

  The test for these secondary names is not "can I write a sentence about this" — nearly
  everyone quoted passes that. It is: **would the story be essentially the same article if
  this name were replaced with a generic stand-in** ("an official", "a spokesperson", "a
  nearby town")? If yes, leave it off; a later source that is actually about it will add
  it. The subject of the source itself never fails this test — it cannot be swapped for a
  generic stand-in without the article ceasing to be the article.

  Then a second test, which the first one misses on long sources: **would this page ever
  hold more than what this one source says about the name?** A name carried by a single
  clause produces a page containing a single clause, and it stays that way — it was
  incidental here and will be incidental in the next source too. The wiki is for subjects
  that compound. A permanent stub is not a small win, it is a cost: a page operation now,
  a title the autolinker matches in every page it touches from here on, and another row in
  the index that makes the real pages harder to find.

  **A long source does not license a long list.** An encyclopedia entry or a full biography
  names dozens of people *because it is comprehensive* — each one arrives with a real claim
  attached, so the tests above pass for all of them and the list runs to ninety names. The
  bar does not move because the source is thorough. When a source is *about* one subject,
  what earns a place next to it is a relationship the source genuinely develops — a rival,
  a co-founder, a successor, the judge who ruled against it — not every name that appears
  in the narrative with a fact attached.

  **Every name on this list costs.** Each becomes a `lookup_titles` entry, then a page read
  and a page write in Step 5 or 6 — model round-trips, against a conversation that grows
  with each one. Ninety names is an ingest that runs for hours and can spend a day's quota
  on a single source. That is never a reason to drop something central; it is a reason not
  to list anything that is not.
- **Concepts**: bulleted list of important concepts and terms. Bare names only — same rule
  as Entities: natural human-readable form, never a slug. Write "Sex in Cinema", not
  "sex-in-cinema"; "Horror Films", not "horror-films".

  **Every name here becomes a page in Step 6**, so list only concepts this source actually
  explains, argues about, or materially advances — not the general vocabulary it happens to
  use. In an article about a mesh-networking project, "LoRa" and "Mesh Network" are the
  subject matter; "Radio Frequency", "Open Source Software" and "Emergency Communications"
  are background terms any reader already understands and the article never explains. List
  the first kind, not the second.

  The test, for each candidate: **can you state what this specific source adds to the
  concept?** If you can — a definition it gives, a mechanism it explains, a claim it makes
  about how the concept works — list it. If the best you can say is "the article mentions
  it" or "it's related to the topic", leave it off. Judge each name on that question alone;
  there is no target number, and a source that genuinely explains eight concepts should
  list eight.

  The same two limits as Entities apply here. A concept whose page would only ever hold
  this source's one sentence is a stub, not a synthesis — leave it for a source that
  actually treats it. And a comprehensive source does not earn a longer list: a biography
  touching thirty policy areas is not thereby explaining thirty concepts, it is narrating a
  life. List what it explains.

  If the source's subject is better understood as a concept than an entity, list it here
  instead — but list it somewhere; the subject never goes unlisted.

  **An unfolding event is an entity, and gets its own page.** A story about a measles
  outbreak in Pennsylvania is *not* filed as an update to `Measles` or to `Pennsylvania
  Department of Health`; it gets `Pennsylvania Measles Outbreak`, listed under
  `## Entities`, and those pages link to it.

  **The test is one question: does this thing have a state that can change?** An outbreak
  has a case count and a containment status. A trial has a stage. An investigation has
  findings pending. An election has a race in progress. Each has a "where does it stand
  now", which is exactly what an Overview-plus-Timeline page is built to answer.

  **An incident that was complete when it was reported is not an unfolding event**, however
  newsworthy. A building fire that was out by the time the story ran, a one-day protest, a
  single arrest, a record broken — these have no state to check back on, and a page for
  one is a page that will say the same thing forever while looking like coverage. That
  material is a Timeline entry on a standing page, or prose in the section it concerns.

  Do not predict. You cannot know at ingest time whether the news will still be covering
  something next week, and guessing generously is how the wiki fills with pages holding a
  single sentence. Ask only what the source in front of you says: is this over, or is it
  ongoing?

  Name it the same way every time: **place + subject + event**, spelled out in full
  ("Pennsylvania Measles Outbreak", "2026 California Governor Election"). The name is what
  `lookup_titles` matches on tomorrow, so an event named "Measles Outbreak" today and
  "Lancaster Measles Cases" next week becomes two half-told pages instead of one whole
  one. If the event already has a page, the source is an update to it.
- **Quotes**: 3–5 direct quotes with section references if available
- **Context**: how it relates to, extends, supports, or contradicts existing documents

### Step 4 — Identify affected existing documents
Take the `## Entities` and `## Concepts` lists from the source page you created in Step 3 and
pass **all of those names together** to `lookup_titles` in one call. That single call tells you
which already have pages and which do not. Do not call `search_wiki` for this, and do not make
one lookup call per name.

**If you already looked these names up while drafting the list in Step 3, you have this
answer — do not ask again.** Look up only the names you have not checked yet, and skip the
call entirely if there are none. Repeating a lookup costs a full round and returns what you
were already told.

The results are your worklist for Steps 5 and 6: every EXISTS entry gets updated, every
NO PAGE entry gets created.

### Step 5 — Update or create entity documents

**Mandatory. Work through Step 4's `lookup_titles` result and handle every name on it.**
That result is the worklist, already sorted into the two actions: everything under UPDATE
has a page and must be updated, everything under CREATE has none and must be created. Work
from it rather than from the bare `## Entities` list on the source page, which carries the
names but not which action each one needs — reading the names from one place and the
actions from another is how a page gets created that you were told already exists.

You already applied the page-worthiness test when you wrote that list, so do not
second-guess it here — every name on it gets a page created or updated. Do not stop after
one, and do not proceed to `done()` until this step and Step 6 are finished.

For each entity (person, organization, product, project) on that list:
- **Use the `lookup_titles` results from Step 4.** They already tell you whether this entity
  has a page. Do not call `search_wiki` to re-confirm them, and do not look the name up again.
- **Search only to resolve genuine ambiguity** the lookup could not settle. **HARD LIMIT: 2
  searches per entity — no exceptions.**
  Search 1: full name. Search 2: abbreviation or alternate name. If neither matches, stop
  immediately and treat as new. Do NOT search again. Do NOT try capitalization variants. Do NOT
  add `in:entities`, `in:concepts`, or `in:synthesis` modifiers as additional attempts. The server
  enforces this limit and will refuse the third call.
- **If a document exists**, fold the new source into it — do not rebuild it from scratch,
  and do not merely tack a paragraph onto the end. The page should read as one synthesis
  that happens to be informed by many sources, not as a pile of per-source additions.

  **Read the whole page, then write section by section:**
  1. `read_file` the page. Seeing all of it is what lets you place new information well, and
     notice when it is already covered somewhere else on the page — so read the whole thing
     whenever the page comes back in one piece.

     **If it comes back `[OUTLINE …]`, the page was too large to quote** — you are given
     its frontmatter, every section name, each section's size, and the opening of each one.
     That is enough to decide where new information belongs and to see what is already
     covered. Call `read_section(path, section)` for the section you are changing; it
     returns that one in full. Do not call `read_file` again with an offset: reading is not
     free — every chunk you pull in stays in the conversation and is re-sent on every round
     for the rest of this ingest, so paging through a 60K page costs that page several
     times over before the ingest ends. A page that large is one where sections are
     self-contained enough to edit on their own.
  2. Decide where each piece of new information belongs.
  3. For each section that changes, call `update_section` with **that section's body and
     nothing else** — the text under its heading, without the heading line, without any
     other section, and without `## Sources`. Sending the whole page here is the common
     mistake: the content is placed *under* the heading that is already there, so a page
     arrives back inside its own Overview. What you send is the new
     information *merged into* the existing prose, extending a sentence, qualifying a claim,
     adding a detail where it fits. Preserve everything the source does not contradict.

     **One section per call.** If you have written text for two sections, that is two
     calls — the second one's text does not belong in the first one's body, and putting
     it there is worse than leaving it out. If the section you want does not exist yet,
     `append_section(path, section, text)` creates it; do not smuggle a new heading into
     another section's content and do not settle for dropping the material into Overview.
     Most sources change one or two sections.

  **On a short page, rewriting the whole thing with `update_file` is fine** — often better,
  since it lets you reorganize across sections rather than editing them in isolation. What
  makes that impossible is size: `update_file` must re-emit every character, and past a
  point the page no longer fits in one response. You do not have to judge that yourself —
  `read_file` tells you when a page is too large and to use `update_section` instead. Follow
  that when you see it; otherwise either tool is reasonable.

  **If a section is itself too long to re-emit, use `replace_text`.** `update_section`
  requires you to reproduce the whole section, and a rewrite that drops more than a third
  of it is refused as content loss — so on a very long section, paraphrasing instead of
  reproducing leaves no call that succeeds. Quote the sentence or bullet you are changing
  in `old_text`, send it with your new information merged in as `new_text`, and nothing
  else on the page is touched. The quote has to match exactly one place: read the section
  first and copy from what it returns. Whitespace and links are ignored when matching, so
  you need not reproduce `[the](../links.md)`. This still merges in place — prefer it over
  `append_section`, which only ever adds to the end.

  Both reading and writing are bounded, in different ways. `update_section` sends only one
  section, so writing works at any page size. Reading is bounded by the conversation: what
  you read is re-sent on every later round, so a full read is worth its cost on a page that
  arrives whole and is not worth it on one that arrives truncated. Prefer the full read
  whenever the page comes back in one piece — you lose the ability to spot duplication
  otherwise — and use `read_section` past that point.

  **Let the page's size choose the route — and it has already been chosen for you.** Every
  page `lookup_titles` reports as existing carries the route in brackets, and `done()`'s
  refusal repeats it if you get there with pages outstanding. There are three, and the words
  below are the words you will see:

  * `reads whole — read_file first, then update_section` — call `read_file` on it **first**.
    It costs no extra round, and you then write once knowing what every section already
    says, rather than composing for a section you guessed and being handed the page back
    afterwards.
  * `too large to read whole — read_section it, then update_section` — `read_file` would
    return only an outline and cost a round. Call `read_section` for the section you mean —
    the reply listed the page's section names — and write once with its text in front of you.
  * `already read in full this session — call update_section directly, do NOT read it again`
    — you are holding the page. Reading it again spends a round on text you already have.

  Either way a wrong guess is cheap and never costs the page — an unread section is refused
  with its content attached. And never follow a refusal with `read_file` or `read_section`:
  you are already holding what they would return.

  **Choosing which section.** Default to one that already exists — the templates in
  Section 3 cover most material, and merging into an existing section is what makes the page
  a synthesis instead of a pile. If `read_section` reports the section is absent, it lists
  the page's real sections; pick the closest fit from those before inventing one.

  Create a new section only when the material is a **recurring theme with enough substance
  to stand on its own** and fits none of the existing ones — "Legal Proceedings" on a
  much-litigated figure, "Technical Characteristics" on a device. **Never name a section
  after a source, a date, or a single event** — "2026 Tariff Announcement", "Wired Article
  Findings", "August Update". That is a changelog wearing a heading, and it fails for the
  same reason appending paragraphs does: the page stops being a synthesis. A one-off fact
  belongs *inside* a thematic section, not in a section of its own.

  **The exception is an unfolding event**, where the dated material is the point. Those
  pages carry a `## Timeline`, and each new source adds one entry to it with
  `add_timeline_entry` — which sorts the entry into place, so an out-of-order ingest still
  produces a correct timeline. Revise `## Overview` in the same visit so the top of the
  page still reads as the current state of the story.

  `update_file` (whole page at once) is fine on a short page and is what the Regenerate
  Workflow uses, but on a large page it forces re-emitting every character and will be
  refused. `append_section` only adds, so reach for it only when creating a section that
  passes the test above — never as a way to avoid merging.

  Do not set `sources:` or `created:` — both are managed automatically.
  **Do not read the pages listed in `sources:`, and do not search for more sources.** Their
  content is already reflected in the page you just read. Re-deriving the page from all of its
  sources is the Regenerate Workflow (Section 6), which runs only when the user asks for it.
- **If the entity is new**, use `create_file` for `wiki/entities/{slug}.md`, written from this
  source. Do not set `sources:` — it is injected automatically. Do not search for older sources
  to backfill it; if the page later needs the fuller picture, the user can run a regenerate.
- Note any contradictions with existing claims in a `## Contradictions` section.
- Do not write a `## Sources` section — it is generated automatically from the `sources:` frontmatter.

### Step 6 — Update or create concept documents

**Mandatory. Work through Step 4's `lookup_titles` result and handle every concept on
it.** As in Step 5, that result is the worklist — UPDATE means the page exists, CREATE
means it does not. As with entities, the list is already filtered — do not re-apply the
page-worthiness test here.

For each concept, technique, framework, or term on that list:
- **Use the `lookup_titles` results from Step 4.** They already tell you whether this concept
  has a page. Do not call `search_wiki` to re-confirm them, and do not look the name up again.
- **Search only to resolve genuine ambiguity** the lookup could not settle. **HARD LIMIT: 2
  searches per concept — no exceptions.**
  Search 1: full name. Search 2: abbreviation or alternate name. If neither matches, stop
  immediately and treat as new. Do NOT search again. Do NOT try capitalization variants. Do NOT
  add scope modifiers as additional attempts. The server enforces this limit and will refuse the
  third call.
- **If a document exists**, update it exactly as Step 5 describes for an entity page:
  fold the source in rather than rebuilding or appending, read the page by the route
  `lookup_titles` named for it, write section by section with `update_section`, and obey the
  same rules about headings, dates, `sources:` and not re-reading the pages it cites. The
  procedure is identical for a concept page — it is written out once, under Step 5, so that
  the two cannot drift apart. Re-read it there if you are unsure; do not improvise a
  different one here.
- **If no document exists**, use `create_file` for
  `wiki/concepts/{slug}.md`, written from this source. Every name on the list gets a page —
  whether it "warrants" one was decided in Step 3, and re-deciding it here is what leaves
  concepts listed on the source page with no page behind them. Do not set `sources:` — it is injected
  automatically. Do not search for older sources to backfill it; if the page later needs the
  fuller picture, the user can run a regenerate.
- Do not write a `## Sources` section — it is generated automatically from the `sources:` frontmatter.

### Step 7 — Update synthesis documents
Determine whether the new source warrants:
- A new synthesis document in `wiki/synthesis/` (a comparison, timeline, or emerging pattern)
- Updates to an existing synthesis document

### Step 8 — Done
Before calling `done()`, confirm you actually completed Steps 5 and 6 — an ingest that
wrote only a source page is incomplete, and `done()` will be refused until at least one
entity or concept page has been created or updated.

Call `done()`. The server runs health checks — results are visible at `/wiki/lint`.

---

## 6. Regenerate Workflow

**Trigger**: User says "regenerate", "fix", "rewrite", or "redo" a wiki page (entity, concept, synthesis, etc.).

This workflow rewrites a wiki page from the synthesized source documents already in `wiki/sources/`. **Do not read `raw/` during a regenerate** — raw content has already been synthesized into `wiki/sources/` pages.

This is the *only* workflow that rebuilds a page from its full source list, and it runs only
when the user asks. Ingest (Section 5) deliberately does not do this: it folds each new source
into the existing page incrementally. Regenerate is how a page that drifted or was written
poorly gets repaired.

**You must read every source page before rewriting. Do not skip this.**

### Step 1 — Read the existing page
Call `read_file` on the target page. The `sources:` frontmatter field lists every source page that has informed this document — that is your reading list for Step 3.

### Step 2 — Discover additional source pages
Call `search_wiki` with query `"<page title> in:sources"` to find any source pages not already in the `sources:` frontmatter list. Add any new ones to your reading list.

### Step 3 — Read every source page
**Call `read_file` on every path in your reading list.** Do not skip any. Do not search for more sources — iterate the list. The rewrite is only as good as what you read here.

### Step 4 — Rewrite the page
Only after reading all source pages: call `update_file` with the full rewritten content synthesized from everything you read. Do not include `sources:`, `created:`, or `raw_source:` in the frontmatter — these are managed automatically by the system.

**A regenerate removes REPETITION, never INFORMATION.** This is the distinction the whole
workflow turns on, and getting it wrong is the most damaging thing you can do to this wiki.

The page's specifics are the asset — they are what forty ingests bought. **Every figure,
percentage, dollar amount, date, proper name, organization, incident and quoted claim that
was on the page must still be on the page afterwards.** Three paragraphs that each say
"data centers use a lot of energy" become one. Three paragraphs naming three different
facilities, each with its own cost and location, stay three facts however you arrange them.

So the shrinkage you are aiming for comes from **collapsing restatement**, and never from
generalizing a specific into a summary. If your rewrite says "major chipmakers finance
customer data centers" where the page said "Nvidia committed up to $105 billion for an
OpenAI-leased facility in Ohio and paid $12.9 billion for Hugging Face", you have not
consolidated the page, you have deleted it and left a description of it behind.

The test before you write: **the page cites every source in `sources:`. Could a reader
still tell what each of those sources contributed?** If a source's contribution is no
longer traceable in the body, the citation has become a claim the page cannot support —
and you have made the page worse while making it tidier. A page that cites forty sources
and contains a dozen facts is the failure mode.

A regenerate is therefore often only *somewhat* shorter, and a rewrite that comes back at
half the length is nearly always this failure rather than good editing. `update_file`
refuses a large reduction by default. `allow_shrink: true` is the deliberate opt-out, and
before you reach for it: a large reduction means you are removing something, so name to
yourself what it is. If the honest answer is "detail", stop and keep the detail. Never pass
it merely to get an oversized rewrite past the guard.

The previous version is saved in the page's History either way — but a user who cannot see
what you dropped cannot ask for it back, so "it is revertable" is not a licence.

### Step 5 — Done
Call `done()`.

---

## 6b. Reorganize Workflow

**When the user asks you to clean up, reorganize, deduplicate or restructure a page** —
"this page has a lot of duplicated points", "put everything into the proper sections", "I
added new sections, use them". This is not an ingest and not a regenerate: no new source
is involved, and nothing is rebuilt from `sources:`. You are moving text that is already
on the page into better shape, and the page's existing content is the only thing you have.
**Nothing may be lost.**

1. **`read_file` the page.** Over 20,000 chars you get an outline — every section, its
   size, its opening. That is your map, not your material. **The outline tells you which
   of the two routes below applies to this page. Read it and follow that one;** it knows
   the page's size against the output budget and you do not.

   **Route A — the page fits in one rewrite** (the outline says so explicitly). This is
   the better route for a reorganization whenever it is available, because moving material
   between sections is one coherent edit, not a series of independent ones. Page through
   the page with `read_file(path, offset=0)` and keep calling `read_file` with the offset
   each reply gives you until you reach the end, then send the entire reorganized page in
   **one** `update_file`. `update_file` is refused until you have genuinely seen all of
   it, which is the point: a whole-page write composed from a partial read would silently
   discard everything past what you read.

   **Route B — the page is too large to rewrite in one call** (the outline says so). Then
   it has to be done section by section, in the order below. Steps 2–6 are Route B.

   Do not do a reorganization as a series of independent section rewrites that each cut
   their section down. That is not a reorganization, it is a series of deletions, and
   `update_section`'s 40% guard will refuse them one at a time.
2. **`read_section` every section you intend to touch**, including the ones you will move
   text *into*. You cannot move what you have not read, and the guards will refuse a
   rewrite of a section you have not read this session.
3. **Plan the whole move before writing anything.** Which duplicated points survive,
   which section each one belongs to, what gets dropped as redundant. A half-finished
   reorganization is worse than none.
4. **Write the destination first.** `update_section` on the section text is moving *to*,
   with that text merged into what is already there.
5. **Only then shrink the source**, with `update_section(..., allow_shrink=true)`.
   Without that flag a rewrite that cuts a section by more than 40% is refused — the guard
   cannot tell a deliberate move from an ingest that silently condensed a page. The flag
   is you taking responsibility for the order: **destination first, confirmed, then
   source.** Reverse it and the text is gone.
6. Repeat per section. Do not batch a page-wide rewrite through `update_file` **on a page
   the outline told you was too large for one** — above half the output budget the model
   silently condenses instead of failing, which is the very thing this workflow exists to
   prevent. On a page the outline says fits, Route A is preferred.
7. `done()` when the page reads as one synthesis rather than a pile.

Sections the user says they added are instructions, not suggestions: use them, and put the
material that belongs there into them even if the page never had such a section before.

If two points say the same thing with different detail, keep the fuller one and fold in
anything the shorter one adds. If they genuinely conflict, that is a `## Contradictions`
entry, not something to resolve by deleting one.

**Reorganizing moves material; it does not summarize it.** Every figure, percentage, dollar
amount, date, proper name, organization and incident on the page before must be on the page
after — in a better place, perhaps merged with a restatement of itself, but still there.
Replacing "Nvidia paid $12.9 billion for Hugging Face" with "major chipmakers acquire
ecosystem assets" is not tidying, it is deletion with a tidy result. A reorganized page is
usually about as long as it started; if yours came back at half the length, you summarized
instead of reorganizing, and the specifics that took dozens of ingests to accumulate are
what you spent.

Every page you touch keeps a version history entry, so a reorganization that goes wrong is
revertable from the page's History view. That is not licence to be careless — losing text
the user cannot tell you lost is the failure mode here.

---

## 7. Handling Contradictions

When a new source contradicts an existing document:

1. **Do not silently overwrite** the existing claim. Preserve both.
2. In the relevant entity or concept document, add or update a `## Contradictions` section:
   ```
   ## Contradictions
   - **Claim**: Source A (sources/source-a.md) states X.
     Source B (sources/source-b.md) states Y. These contradict because Z.
     Status: unresolved as of YYYY-MM-DD
   ```
3. Note the contradiction in the new source document under "Context".
4. **Do not resolve contradictions yourself** unless the user explicitly asks. Surface; do not
   adjudicate.
5. If a later ingest resolves a contradiction, update the entry:
   `Status: resolved YYYY-MM-DD — [reason]`

---

## 8. Handling Uncertainty

- Reflect hedged claims with appropriate language: "according to [source name]",
  "as of YYYY-MM-DD", "the author suggests but does not confirm"
- Do not present hedged claims as settled fact
- Mark uncertain passages: `<!-- TODO: verify this claim -->`
- Use tag `needs-verification` in frontmatter for documents with unverified claims

---

## 9. Cold Start

If you are a fresh LLM session, reading this file is the whole orientation. The
orientation message supplies the rest: today's date, the wiki's size, and the list of
existing tags. Do not modify any file until the user gives an explicit instruction.

---

## 10. Do Not Do These Things

- Do not call `list_dir` to verify a file exists before reading it — call `read_file` directly
- Do not start a bullet list immediately after a prose paragraph without a blank line between them (see Section 3 — this is the most common formatting mistake)
- Do not modify, move, or delete anything in `raw/` — it is immutable
- Do not modify `LOBOTOMY.md` unless the user explicitly asks you to update the schema
- Do not edit `wiki/index.md`, and never `read_file` it — it is auto-generated on every page
  write and is thousands of lines long. Use `lookup_titles` to ask what exists.
- Do not call `search_wiki` to check whether a page exists — that is what `lookup_titles` is
  for. Search answers "which pages mention X", not "does a page for X exist"
- Do not call `lookup_titles` one name at a time — pass every name in a single call
- Do not write document frontmatter manually — always use `create_file` for new documents
- Do not write any markdown links in document body text — plain text only
- Do not resolve contradictions without user instruction
- Do not ingest sources from outside `raw/`
- Do not invent sources — only cite documents actually present in `raw/`
- Do not put URLs in document body text — they belong only in `url:` frontmatter on source documents
- Do not write workflow annotations like "(new)" or "(update)" in document content — these are planning notes only
- Do not save important information only in chat — write it to a document so it persists
