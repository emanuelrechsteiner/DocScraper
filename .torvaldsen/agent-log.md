# Agent Log

> Append-only session history. Each entry records what an agent did and why.

---

## 2026-03-22 — Bootstrap Session

**Agent:** Claude Opus 4.6
**Phase:** Pre-Phase (Bootstrap)
**Duration:** ~1 session

### What I Did
- Bootstrapped Torvaldsen atomic development workflow
- Created `.torvaldsen/` directory structure (config.json, scope-manifest.json, agent-log.md, blocked-issues.md, phase-summaries/)
- Installed Torvaldsen rules into `.claude/rules/` (torvaldsen-workflow.md, torvaldsen-commits.md, torvaldsen-scope.md, python-fastapi.rule.md)

### Why
- Project had no Torvaldsen setup despite being a multi-phase effort (audit cleanup + Parsify API + billing + deployment)
- A comprehensive audit identified 12 factual errors, 5 exaggerations, and 3 critical blockers
- Torvaldsen provides the tracking infrastructure needed before implementing any fixes

### What's Next
- Run `/brainstorm` to generate all 9 living artifacts with Phase 0 (audit fixes) included
- Run `/decompose` to create GitHub issues with milestones
- Begin Phase 0 via `/issue <#>` loop

---

## 2026-03-22 — Brainstorm Session

**Agent:** Claude Opus 4.6
**Phase:** Pre-Phase (Brainstorm)
**Duration:** ~1 session

### What I Did
- Generated all 9 Torvaldsen living artifacts:
  - `RESEARCH_FINDINGS.md` — 11 technical domains evaluated (FastAPI, PostgreSQL, ARQ, Stripe, Railway, etc.)
  - `SPECIFICATION.md` — 6 features (F000-F005), 4 user stories, API design system
  - `ARCHITECTURE.md` — 7 ADRs, system diagrams, data flow, security architecture
  - `BRAINSTORM.md` — 6 phases, ~57 atomic issues, timeline estimate (~9.5 weeks)
  - `CONVENTIONS.md` — Python patterns, file structure, API patterns, testing patterns
  - `START_HERE.md` — Onboarding entry point
  - `PROJECT-STATUS.md` — Living progress dashboard
  - `CLAUDE.md` — Updated with Torvaldsen workflow references
  - `CONTRIBUTING.md` — Contribution guide with Torvaldsen workflow
- Updated `.torvaldsen/scope-manifest.json` with 6 features (F000-F005)
- Updated `.torvaldsen/config.json` with brainstorm status

### Key Decisions
1. FastAPI over Django REST Framework — native async matches crawl4ai (ADR-001)
2. ARQ over Celery for job queue — lightweight, async-native (ADR-003)
3. API key auth over OAuth — simplest for developer API (ADR-004)

### What's Next
- Run `/decompose` to create GitHub issues with milestones from BRAINSTORM.md
- Lock scope manifest
- Begin Phase 0 (Codebase Cleanup) via `/issue <#>` loop

---

## 2026-03-22 — Decompose Session

**Agent:** Claude Opus 4.6
**Phase:** Pre-Phase (Decompose)
**Duration:** ~1 session

### What I Did
- Created 24 GitHub labels (6 phase, 6 type, 8 area, 4 workflow)
- Created 6 milestones (Phase 0-5)
- Created 51 GitHub issues (#2-#52) across 6 phases:
  - Phase 0: 11 issues (codebase cleanup)
  - Phase 1: 11 issues (FastAPI REST wrapper)
  - Phase 2: 8 issues (billing and usage)
  - Phase 3: 9 issues (CI/CD and deployment)
  - Phase 4: 5 issues (docs and landing page)
  - Phase 5: 7 issues (SDK and launch)
- Locked scope manifest with all issue numbers
- Updated BRAINSTORM.md with issue numbers
- Updated PROJECT-STATUS.md with actual counts
- Created scope-lock git tag

### What's Next
- Begin Phase 0 via `/issue #2` (first available issue)
- All Phase 0 issues are parallel-safe — can work on multiple simultaneously
- Run `/clear` between issues

---

## 2026-06-17 — Legacy Baseline Reconciliation

**Agent:** Claude Opus 4.8
**Phase:** Baseline adoption into Torvaldsen
**Duration:** ~1 session

### What I Did
- Discovered a three-way desync: tracking docs said "Phase 0 / 0%", git history
  had 47/51 issues implemented on `development`, and GitHub showed all 51 issues OPEN.
- Root cause: legacy project built ad-hoc *before* Torvaldsen; all work committed to
  `development` (65 commits ahead of `main`, 48 unpushed) but never merged to the
  default branch, so `closes #N` never fired.
- Committed previously-uncommitted delivered work in clean commits:
  - git hygiene (untrack legacy .DS_Store/__pycache__/egg-info, extend .gitignore)
  - **SC001**: Clerk dashboard auth (backend) + React/TS developer dashboard (frontend)
  - new unit tests (cleaner, chunker, repositories, schemas)
- Recorded SC001 as a post-hoc scope addition in scope-manifest.json (no fabricated rationale).
- Merged `development` → `main`, pushed both, tagged the baseline.
- Closed the 47 delivered issues (#2–#41, #46–#52); left #42–#45 OPEN as future work.
- Reconciled PROJECT-STATUS.md / START_HERE.md to the true delivered state.

### Honest Gaps (fail-loud)
- **#42–#45** (landing page + 3 docs issues): genuinely not built — kept OPEN.
- **Quality debt**: 89 ruff errors, 10 pytest collection errors — recorded as risks R4/R5, not hidden.
- **SC001 vs ADR-004**: Clerk third-party auth diverges from the API-key decision; flagged for an ADR update.

### What's Next
- Optional cleanup cycle (`ruff --fix`, fix test-collection errors) before new features.
- Future work via `/issue #42`…; review whether the dashboard already satisfies #42.
- Consider `/phase-gate` discipline going forward now that the baseline is clean.

- [Auto-handoff written: 2026-07-25 → `/Volumes/NvME-Satechi/1-PROJECTS/Development/PHASE_IV/DocScraper/.torvaldsen/handoff-2026-07-25-baf88c3a.md`]

---

## 2026-07-25 — Audit, Hardening & Dashboard Repair (SC002)

**Agent:** Claude Fable 5 as team lead, coordinating 13 specialised sub-agents
**Phase:** post-baseline (SC002)
**Branch:** `fix/api-auth-ssrf-hardening` (local only — not pushed, no PR)

### What I Did

Ran a full audit (four parallel read-only agents: `api/`, `src/docscraper/`, UI
inventory, quality baseline), then fixed the findings in successive waves with
file-disjoint sub-agents.

**Audit result: 31 findings — 5 CRITICAL, 8 HIGH, 11 MEDIUM, 7 LOW.**

The four CRITICAL API findings were independently verified before any fix was
dispatched (they were severe enough not to take on trust):

1. `require_auth` existed in `api/middleware/auth.py` but was **imported by no
   router** — every `/api/v1/*` endpoint was anonymous. No auth middleware, no
   router-level `dependencies=` either.
2. `user_id: str = "user_default"` was a plain query parameter in 7 places →
   `POST /auth/keys?user_id=<victim>` returned the victim's fresh raw API key.
3. SSRF: `HttpUrl` only checks syntax — cloud-metadata (`169.254.169.254`) and
   loopback targets were reachable, both as scrape target and as `webhook_url`.
4. Path traversal: `ProcessRequest.input_dir` was a free string handed to the
   processor → `{"input_dir": "/etc"}` processed arbitrary host directories.

Fifth CRITICAL (library): the documented `PostScraperCleaner` had **lost** the
code-block protection its older sibling `DocumentCleaner` still had — cleaning
patterns could rewrite content *inside* fenced code blocks. The existing test
`test_preserves_code_blocks` ran against the other cleaner and never caught it.

Beyond the audit list, the fix agents surfaced further defects:
- Rate limiting was not merely misconfigured but **never active at all** — the
  slowapi `Limiter` was wired to neither `SlowAPIMiddleware` nor any decorator.
- Usage was recorded under a slice of the raw bearer token while being read by
  verified `key_id` — usage reporting was structurally always empty.
- `pages_scraped` could never be non-zero: only the request middleware called
  `record()`, and it never had a page count (a scrape returns 202 immediately).
- `output_files` held the **visited URLs**, not on-disk filenames — the new
  download workflow would have 404'd on every click.
- `output_format` was accepted by the API and silently ignored by the engine.
- `stripe>=8.0.0` in `requirements.txt` predates the SDK's async API entirely —
  a clean install would have resolved a version where the async fix cannot work.
- `tests/test_directory_mirroring.py` returned `False` instead of asserting, so
  it could never fail; it was also a manual smoke script with a hardcoded
  personal absolute path and a live OpenAI call.

**Dashboard (SC002):** the SC001 frontend called `/api/v1/dashboard/*` endpoints
that were never implemented beyond `/dashboard/me`, and the two core workflows
(start a scrape, retrieve results) existed only in the Tkinter GUIs. Built the
Clerk-authenticated `api/routers/dashboard/` package (7 modules, 14 endpoints)
plus the frontend for both workflows. Closed the API-key bootstrap gap the auth
hardening created (keys are now minted from the dashboard session, as ADR-008
anticipated). Frontend went from zero tests and no CI coverage to 76 tests and
its own CI job.

### Key Decisions

1. **Repair and extend the existing React dashboard** rather than build a new
   GUI or modernise Tkinter — its stack (React 19, React Router v7, Tailwind v4,
   shadcn/Radix, Clerk) is already current; the gap was the missing backend
   surface, not the design. Approved by the human, recorded as SC002.
2. **Rate limiting and usage keyed on `User`, not API key** — see ADR-009.
3. **Dead `MemoryAdaptiveDispatcher` removed rather than wired in.** Verified
   against installed crawl4ai 0.8.5: `arun()` takes no `dispatcher`; only
   `arun_many()` does, and switching to it would bypass `scrape_page()` — the
   override point `GUIScraper` relies on for live progress. Wiring it in would
   have silently broken GUI progress reporting.
4. **No history surgery** for two commits (`9702d82`, `11ef32d`) that picked up
   foreign-but-correct changes via the shared git index; documented instead.

### Honest Gaps (fail-loud)

- **DNS rebinding** on the SSRF guard is narrowed, not closed — nothing pins the
  validated IP into the subsequent connection. Documented in `url_guard.py`.
- **Usage display is not multi-worker safe**: enforcement counts via Redis
  across processes, but `get_summary`/`get_daily_breakdown` still read
  process-local state. Must be closed before scaling beyond one worker.
- **Cancelled jobs** are terminal now, but no cancel endpoint exists anywhere,
  so that path is unreachable by any real workflow.
- **Only in the Tkinter GUIs**, with no API route and therefore no web UI:
  cleaning-rule toggles, chunking parameters, per-job cost caps, config presets.
- The **audit's ReDoS claim was empirically disproved** for the named patterns
  (no trailing anchor → no catastrophic backtracking). The DOTALL fix is still
  correct, but for a different reason: greedy `.*` could swallow an entire
  unrelated following section. Recorded rather than overclaimed.
- Two commits carry foreign-but-correct content (see Key Decision 4).

### Verification

803 pytest passed / 4 skipped (baseline 570) · ruff clean · mypy clean
(`api/` 48 files, `src/` 21 files) · frontend typecheck clean (was 3 errors) ·
76 frontend tests passed (were none) · frontend build clean.
`alembic heads` shows a single head — the two new migrations, authored by two
concurrent agents, chain linearly.

### What's Next

- **Human approval required** for three irreversible operations: push the
  branch, open the PR, apply the migrations (`alembic upgrade head`).
- Follow-ups, none blocking: split oversized modules (`processor.py` 1186 lines
  is the worst and is the structural root cause behind the two diverging
  cleaning engines); migrate usage display to Postgres for multi-worker
  correctness; `ProcessRequest.output_format` has the same silent-fallback
  pattern that was just fixed on `ScrapeRequest`.
