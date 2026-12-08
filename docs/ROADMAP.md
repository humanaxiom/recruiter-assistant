# Roadmap — a live pilot, and what to build for it

**Updated 2026-08-27.** The product is deployed on a dedicated box and **four
people are using it.** The CIO is supportive and HR is satisfied with what was
presented. The build phase is open again.

> **What changed, and why this file is a quarter of its former size.** Everything
> above this line was previously framed as *pilot readiness* — reaching a user was
> the goal, and the file had accumulated eight months of closed work arguing about
> how to get there. That question is answered. The closed Part A chronicle (A0–A7,
> the 21-instance defect taxonomy, the resolved authorization and ranking work)
> now lives in
> [docs/archive/ROADMAP-2026-08-24-part-a-and-history.md](archive/ROADMAP-2026-08-24-part-a-and-history.md),
> whole, with its measurements intact. **Nothing open was dropped** — every live
> item is below.

## The rule that replaces "get a user"

> **The four people on the pilot box can do their real hiring work in it, and
> what they hit gets fixed before anything they haven't hit gets built.**

User-sourced work outranks self-sourced work. That is the whole discipline, and
it is the only thing that has ever reliably stopped this repository from
gold-plating itself — see the archived
[RESET.md](archive/RESET-2026-08-24.md) for the measured version of why, and
`CLAUDE.md` §Economy for the thresholds it is enforced by.

A feature below is worth starting **when a pilot user's experience calls for it,
or when it is the thing you'd show the CIO next.** Not because it is the most
interesting card on the menu.

---

## Where things stand

| | |
|---|---|
| Deployment | Dedicated box, **4 users**, live |
| Pipeline | Upload → parse → rank → shortlist; JD ingest; blind review, PII encryption, audited reveal — all working end to end |
| Authorization | CAS identity, session role enforcement on writes, CSRF on all 12 browser write routes, auditor viewer — shipped (ADR-019/033/034/035/036) |
| Ranking honesty | Evidence cliff, five fallback sub-scores, and the stage-3 fail-open are all **disclosed on screen** (ADR-037/039/040/041) |
| Ranking quality vs. real postings | Vocabulary recognises **54.8%** of real SFU qualification statements — see [Open item 3](#3-the-remaining-452-of-a-real-posting) |
| Verification | `verify.sh` (code) · `smoke.sh` (screen) · `doctor.sh` (data) · `model-check.sh` (before a model swap) |

---

# Open work

> ## ⏸ 0. PAUSED — throughput is a hardware ceiling (user decision, 2026-09-09)
>
> **Feature work is paused pending datacenter hardware.** Shown that a
> 315-candidate requisition needs ~11 hours of parsing, the user's call was:
> *"this is not very good. a human can rank those at a fraction of the time. so
> maybe we are not ready to proceed until the data center hardware is ready."*
>
> **The arithmetic supports it.** One résumé parse is 2–3 SEQUENTIAL LLM calls
> (`resume_core_v1`, `resume_skills_v2`, `cover_letter_v1` when present), so
> `max_jobs=4` puts up to **twelve concurrent requests on one GPU** serving a
> 20B model — relocating the queue into Ollama rather than raising throughput.
> Against the profile's ~35s uncontended call, the floor for 75 résumés is
> ≈1.8 h; observed ≈2.5 h. **Within ~1.4× of the floor**, so tuning is worth
> ~30%, not 10×. Measured with gb10 verified free of foreign workload.
>
> **Do not spend a session optimising the queue against this ceiling**, and
> specifically do not raise `max_jobs` — §"Never diagnose the model on a
> contended peer" and `HANDOFF.md` lesson 7 both apply. A step change needs
> more or faster GPUs, a smaller model, or fewer calls per résumé.
>
> **The comparison that actually matters is not wall-clock.** 11 machine-hours
> cost ~0 human attention; a recruiter screening 315 résumés at two minutes
> each spends ~10.5 of their own. On cost the tool already wins. The damage is
> **iteration latency** — a wrong JD or manager prompt is discovered tomorrow.
> That is what better hardware genuinely buys, and it is the argument to make
> to the infra team.
>
> **In parallel:** the user is reviewing `feat/candidate-roster-csv` with Codex
> and talking to the infra team. Next session starts from those two inputs, not
> from this menu.

Ordered. Items 1–2 are what a live deployment now demands; 3–5 are carried
engineering residuals that the pilot has made either more or less urgent.

## 1. Operating a real deployment

The pilot box is no longer a dev stack, and three things that were acceptable
without users are not acceptable with them.

- **✅ `FLASK_SECRET_KEY` — CLOSED 2026-09-03.** Was the highest-severity item in
  this file: the literal `dev-only-change-me` was committed in both compose
  files, so anyone who could reach the frontend could forge a session for any
  role. Fixed in three layers, because any one alone leaves a hole —
  `quickstart.ps1` generates it, both compose files now take it from the
  environment (`${FLASK_SECRET_KEY:?…}`, so `.env` actually wins), and
  `validate_startup_session_secret` refuses to boot a CAS-enabled deployment on
  any published default or an empty value.

  **Two things this leaves for an operator, not a session.** The generator
  originally skipped values that were merely *published* rather than blank —
  which would have skipped every `.env` created while compose hard-coded the
  literal, i.e. exactly the deployments needing rotation. That is fixed, but it
  means **the pilot box still needs `scripts/quickstart.ps1` run against it**
  (needs `pwsh` 7; it does not parse under PowerShell 5.1). **Rotating
  invalidates every live session**, so tell the four users before doing it
  rather than letting it look like a fault.
- **`pg.jobs_stuck` is still missing from `doctor.sh`.**
  [core/src/doctor.py:174](../core/src/doctor.py#L174) checks `pg.resumes_stuck` and
  nothing checks `jobs.failure_reason IS NOT NULL` or draft jobs with no
  `parsed_at`. This is precisely why 20 dead JDs sat behind a `parsing…` spinner
  for 24 hours until a human noticed. The display bug is fixed; the *detection*
  gap is not. ~1h.
- **Retention is stored and never enforced** ([ddl.py:132-133](../core/src/models/ddl.py#L132)
  defines and constrains `retention_days`; no purge path reads it). With real
  candidate documents on a real box this moves from hygiene to a FIPPA/PIPEDA
  commitment the product makes and does not keep. Related and still a **recorded
  deferral needing an HR decision**: revoke-and-purge semantics (ADR-026 §4) —
  the repo's first destructive PII operation, and it needs its own security
  review before any code.

**Also now real, previously theoretical:** blobs are permission-gated but
unencrypted ([blob_store.py:116-121](../core/src/storage/blob_store.py#L116)); the
email hash is unsalted ([pii.py:101](../core/src/services/pii.py#L101)) while the
skill hash *refuses to boot* unsalted — the codebase disagrees with itself; audit
immutability is convention only ([ddl.py:317-338](../core/src/models/ddl.py#L317));
`/health` is shallow, with no readiness, metrics, tracing or correlation IDs.
There are no backups and no restore drill.

## 2. Capture what the four users hit

✅ **DONE 2026-09-09** — [docs/pilot-feedback.md](pilot-feedback.md) exists,
newest-first, with the DTO's bundle request recorded verbatim and the three
2026-09-09 reports that #104 closed. **It earned its keep immediately**: the
DTO's report is what produced the roster feature, and the file is now where
four measured findings live that no test could have produced (the
parse-ordering dependency, the ~29 résumés/hour ceiling, the full-export vs
subset asymmetry, and the Windows-1252 JD encoding).

⚠️ **It carries a standing PII warning at the top, and that warning was
earned.** Real candidate details were committed to that file by the session
that created it — while documenting PII hygiene. Caught before push, history
rewritten. **Read the warning before adding an entry**: describe the defect,
never the person, and redact identifiers out of a quoted user report.

The original reasoning, kept because it still holds: every defect the pilot has
produced arrived by someone mentioning it in conversation, and each was worth
more than a week of inspection — 20 dead jobs, a withdraw form that collected
no reason, hashed skill labels where words belonged.

## 3. The remaining 45.2% of a real posting

The A2 vocabulary merge took coverage of real SFU qualification statements from
15.6% to **54.8%** (ADR-042). The rest is a genuine long tail — MRI/MEG methods,
microfabrication, study-permit requirements, role-specific knowledge — and the
parse-time skill-family classifier that addresses it **shipped disabled**
(ADR-044). `match_use_classified_families` defaults `False`
([settings.py:213](../core/src/settings.py#L213)): the field is written and the
ranking engine ignores it.

**Two residuals block flipping that flag**, and both are real work:

1. **Shared `Skill` nodes overwrite each other.** Two candidates with the same
   out-of-vocabulary phrase clobber each other's `classified_categories`, and a
   re-parse that declines to classify leaves the prior value in place. Needs the
   field cleared on every write, plus a test for the re-parse case.
2. **No accuracy measurement exists.** The eval corpus is blind to the classifier
   by construction — all 20 fixtures hold only in-vocabulary skills — so a green
   `ranking-evals` run says nothing about whether the classifications are right.

**What the pilot changes here:** an unscripted real posting can still show a wall
of red *"— missing · must-have"* chips for skills a candidate plainly has. Four
users are now seeing that surface directly. If they report it, this item is
item 1.

**Still needing a product decision — and its precondition is now met.** Many
merged terms are *competencies* (communication, leadership, problem-solving), not
named tools, and `years × recency × ontology_weight` is a semantically odd model
for "three years of interpersonal skills, last used 2024". This was deferred with
owner *"corpus owner + HR, with pilot data"*. **There is now pilot data.** Options
are in ADR-042 §2; the deferral was correct, and it has expired.

## 4. The evals gate has four blind spots

Every scoring change is only as trustworthy as `ranking-evals`, and it cannot see
four things. All four are corpus-owner work — new fixtures re-band the corpus, so
none is a drive-by.

| Blind spot | Consequence |
|---|---|
| **ADR-008 hashing, by construction** — `run_evals.py::_skill_rows_for` reimplements the stage-2 Cypher in Python and can never produce an `h:` key | The largest of the four. Closing it forces a must-have miss for every honest fixture and **re-bands the whole corpus** |
| **The A2 vocabulary merge** — the corpus's 19 skill canonicals intersect A2's 225 newly-categorised ones at **∅** | A green run on a vocabulary change is byte-identical to `main` and carries *no information* about its correctness |
| **No ordering control for `seniority` or `vector`** | Measured: wiping seniority moved 8 of 20 fixtures and **exited 0**; flattening vector moved 6 of 20 and **exited 0** |
| **`expected_rank_band` is never enforced** — and enforcement is 🔴 blocked on a three-way contract conflict, not on the r18 violation it was assumed to be | Two fixtures currently violate their own declared bands. See the archived A3 for the three contracts and why retagging fails |

## 5. Carried residuals — recorded, not scheduled

Small, real, and none of them blocking. Fix one when you are already in the file.

**Ranking honesty**
- The evidence cliff is **disclosed, not removed** (ADR-040): candidates past
  `evidence_k=15` still lose 40% of the composite for reasons unrelated to merit,
  and upward mobility is still suppressed. Removing it means evaluating every
  retained candidate, or splitting structured screening from evidence-enriched
  ranking with distinct labels — that is **feature card 1**'s territory (below) and a product decision.
- Reverse match carries the identical fabricated zero (`match_reverse_evidence_k = 10`), untouched.
- Disclosure reaches the **entry-detail panel only** — shortlist card tiles and the CSV export still render a bare `0` / `100`.
- Renormalising the remaining sub-weights when a dimension is unmeasurable is open, and needs the same HR decision as item 3: is "no work history at all" neutral-weighted, or does it genuinely mean no seniority?
- Reverse match fails **open** at stage 3 and is **unwrapped at stage 2** (`orchestrator.py:955-970`), so a stage-3-only fix leaves half the problem.

**Data quality**
- **`department` is free text and will not group.** Measured on three real SFU JDs through `jd_extract_v2`, then confirmed on the full 2026-09-09 re-parse of 18: the same unit came back as "School of Medicine", "Stephen's Family School of Medicine", "Stephen’s Family School of Medicine" and "Stephens Family School of Medicine" — four spellings across the two measurements, three differing only in the apostrophe (today's five rows alone hold three of them). The extraction itself is good; there is no controlled vocabulary for it to land on, and Campus has one only because SFU has exactly three. **The cheap mitigation is a datalist of the departments already in use** on the create/edit forms ([job_detail.html](../core/frontend/templates/job_detail.html)), so the second person to type a unit picks the existing spelling rather than inventing one — no HR list required. A real vocabulary is HR's decision, not a guess.

**Operational**
- **In-app split of a combined Taleo export — built on `feat/taleo-inapp-split`, not merged** (SPONSOR_REQUIREMENTS_PLAN §2.0: server-side segmentation with a mandatory confirmation screen, because a mis-split attributes one person's experience to another). Model segmentation with a heuristic fallback: [core/src/services/taleo_split_service.py:370](../core/src/services/taleo_split_service.py#L370); ADR-017 amendment 2026-11-21. The refusal of an unsplit export now points at the in-app split ([core/src/services/combined_export.py:150](../core/src/services/combined_export.py#L150)). Open items, recorded under this item:
  - F1/F2, not done (blocked on an uncontended gb10 run): add `taleo_segment_v1` to `_load_cases` ([core/src/model_probe_live.py:42](../core/src/model_probe_live.py#L42)); pin `TALEO_SEGMENT_MAX_TOKENS`, an unmeasured alias of 8192 ([core/src/services/taleo_split_service.py:32](../core/src/services/taleo_split_service.py#L32)); doctor does not yet warn when the profile lacks it ([core/src/doctor.py:391](../core/src/doctor.py#L391)).
  - `e2e.sh` dies silently on a fresh project: the `OWN_PORTS` `grep -o` pipeline exits 1 under `pipefail` ([scripts/e2e.sh:144](../scripts/e2e.sh#L144)).
  - `e2e.sh` passes `FIXTURES_DIR` only to `stress.py`, not to `smoke.sh`, so smoke cannot find fixtures from a worktree ([scripts/e2e.sh:202](../scripts/e2e.sh#L202)).
  - Export applicant numbering differs from split import numbering: the export numbers rows in `uploaded_at, id` order ([core/src/worker/export_tasks.py:40](../core/src/worker/export_tasks.py#L40)); the split numbers in proposal order ([core/src/services/taleo_split_service.py:333](../core/src/services/taleo_split_service.py#L333)).
  - The split review screen shows no candidate names on a non-blind job; the cause is unverified (the model may have returned none, or `llm_segment` blanks every name at [core/src/services/taleo_split_service.py:383](../core/src/services/taleo_split_service.py#L383)).
  - The résumés table shows raw ISO timestamps in the Uploaded column ([core/frontend/templates/resumes_table.html:49](../core/frontend/templates/resumes_table.html#L49)).
  - Anonymizer residuals, recorded and not to be fixed ([core/src/services/resume_export_service.py](../core/src/services/resume_export_service.py)):
    - Mis-attribution when the first name sits directly before a read-back word ("Art Baer" against "The Art Bar"); a plain stored surname that is a common word vouches on that word ([:638](../core/src/services/resume_export_service.py#L638)).
    - A one-word stored name vouches on an umlaut word elsewhere ("Bär Schuhe") ([:365](../core/src/services/resume_export_service.py#L365)).
    - Letter-glued handles (itsjanedoe, JaneDoeDesigns) are not redacted; the term match is word-bounded ([:278](../core/src/services/resume_export_service.py#L278)).
    - Over-redaction of collapse variants (Haas → "has") ([:395](../core/src/services/resume_export_service.py#L395)).
    - Unlabelled date-shaped phones ("55-51-2345") are not redacted ([:309](../core/src/services/resume_export_service.py#L309)).
    - "Mobile | 2016-2019" loses its date ([:306-309](../core/src/services/resume_export_service.py#L306)).
    - Hyphenated one-word stored names refuse ([:463](../core/src/services/resume_export_service.py#L463)).
    - ẞ refuses ([:612](../core/src/services/resume_export_service.py#L612)).
    - The labelled-number scan is O(matches × line) ([:306](../core/src/services/resume_export_service.py#L306)).
    - Street addresses ship; the scrub list covers postal codes but no street lines ([:19](../core/src/services/resume_export_service.py#L19)).
  - The arq timeout can strand a `building` row for ~3h; the stale reaper threshold is `STALE_MINUTES = 120` ([core/src/services/resume_export_request_service.py:31](../core/src/services/resume_export_request_service.py#L31)).
  - No byte cap or streaming on the export ZIP ([core/src/services/resume_export_service.py:1209](../core/src/services/resume_export_service.py#L1209)).
  - A withdrawn applicant is retained in an export up to the TTL: `withdrawn_at IS NULL` is applied at build time only ([core/src/worker/export_tasks.py:39](../core/src/worker/export_tasks.py#L39)).
- **Interview-question generator (feature 3) — built on `feat/interview-questions`, not merged.** No ADR (fails the ADR bar); reasoning is in the module docstrings and the commit messages. Owed: **S4**, the model-check profile for `interview_questions_v1`. It is unmeasured, and the call uses the unmeasured `REASONING_JSON_MIN_TOKENS` ([core/src/services/interview_questions.py:413](../core/src/services/interview_questions.py#L413)). Measure it on an uncontended gb10 (`GET /api/ps` first). Accepted residuals, recorded not fixed:
  - Blind redactor leaves an email's domain (`[name redacted]@example.test`). Pre-existing and outside this feature: [core/src/services/redaction.py:294-312](../core/src/services/redaction.py#L294). The interview scrub handles it at [interview_questions.py:318-322](../core/src/services/interview_questions.py#L318).
  - The blind redactor's phone pattern lacks en/em dash, U+2010–2015, U+2212, "/" and middle dot separators ([redaction.py:243](../core/src/services/redaction.py#L243)). The interview scrub has its own wider pattern ([interview_questions.py:61-68](../core/src/services/interview_questions.py#L61)).
  - Names embedded in handles or usernames (`jsmith42`, `github.com/janesmith`) are not scrubbed from interview prompts on non-blind jobs. The matcher works on whole name tokens only ([interview_questions.py:236-266](../core/src/services/interview_questions.py#L236)).
  - Cyrillic and Greek look-alikes, and spelled-out emails, bypass the scrub ([interview_questions.py:212-219](../core/src/services/interview_questions.py#L212), [:323](../core/src/services/interview_questions.py#L323)). Nit.
  - Runs of 10 or more digits (ids, grant numbers) are redacted and their questions dropped. Quality, not safety ([interview_questions.py:325-331](../core/src/services/interview_questions.py#L325)).
  - A weak first-name token (e.g. "Will", "June") is not scrubbed alone, only inside the full name. Deliberate: scrubbing it alone would drop every question that uses the word ([interview_questions.py:52-59](../core/src/services/interview_questions.py#L52), [:262-264](../core/src/services/interview_questions.py#L262)).
  - Protected-characteristic questions are prevented only by the prompt rule ([interview_questions_v1.system.j2:34-38](../core/src/prompts/templates/interview_questions_v1.system.j2#L34)). A deny-list was rejected: it would drop legitimate health and immigration-role questions.
  - A superseded run's arq result reads `ready` or `refused`, though it wrote nothing ([interview_tasks.py:159-160](../core/src/worker/interview_tasks.py#L159), [:104-105](../core/src/worker/interview_tasks.py#L104)). Nit.
  - The `unavailable` panel does not re-poll after a transient error during pending ([_interview_questions_panel.html:28-32](../core/frontend/templates/_interview_questions_panel.html#L28)). Nit.
  - POST can regenerate a ready, non-stale set: the claim has no server-side limit ([shortlist.py:298-303](../core/src/api/routes/shortlist.py#L298), [interview_question_service.py:67-68](../core/src/services/interview_question_service.py#L67)). Nit.
- **NIT, security audit 2026-09-18** — `combined_export.looks_like_combined_export`'s false-negative list should also name "a small export (≤7 pages, 2 applicants) is never flagged" — added to the ADR-017 amendment text but worth a one-line pointer here too.
- **NIT, security audit 2026-09-18** — the upload route's `cover_text_map` (`src/api/routes/resumes.py`) is keyed by `basename_lower`, so two same-named cover-named files uploaded from different zip folders in one batch collapse to one map entry (pre-existing behaviour, not introduced by the F2/F3 fixes — `pair_applicants`'s `by_name` dict has the identical property).
- **NIT, security audit 2026-09-18** — `split_taleo_pdf.py`'s `_run_llm_mode` exit-code wiring (`clean and cover_only_count == 0`) is untested; `core/scripts` is outside the coverage gate by design (see the note atop the Makefile's gates target), so this would need a hand-run to verify.
- **Nothing detects "the fix that never ran."** No check reports job edges missing `display_name`, so the next projection-shaped fix will be inert for exactly as long before someone happens to look at a screen. A startup or health-check count of unlabelled edges would have caught the last one in a day.
- **No way to re-project a job without re-parsing it.** `parse_job` re-runs the LLM and can change the extracted requirements, so it is not a safe "refresh the projection" control. A JD re-parse route exists ([jobs.py:318](../core/src/api/routes/jobs.py#L318)); a re-*project* control does not.
- `shortlist_entries.score_breakdown` caches the rendered label, so a graph backfill stays invisible until each job is regenerated.
- **`doctor.py`'s `neo4j.unprojected_jobs` misdiagnoses a zero-requirements job** (2026-09-15): a JD that parsed to no skills has no `REQUIRES` edges by construction, and the finding's remedy ("check the outbox drainer and re-parse") sends the operator after a projection fault that does not exist. The check should join the Postgres side and say "this JD has no requirements" instead. It fires on the pilot's own job today.
- **An auditor's shortlist page view now writes a `read_job` audit row it did not ask for** (2026-09-15): `job_shortlist` fetches the job to decide the zero-requirements banner, and `GET /jobs/{id}` is `log_auditor_read`-audited. Accepted as audit-trail inflation, not a leak; skip the fetch for non-writers if it ever matters.
- The Regenerate staleness bound is wall-clock, not job-time — a 2+ hour ranking reads stale after 1 hour (`shortlist_service.py:276-279`).
- A second Regenerate during a run is silently dropped by the advisory lock with no user acknowledgement (`matching_tasks.py:80-87`).
- ~~Job `306c573c` fails extraction on model output~~ — **resolved 2026-09-09**: it parsed first time under `jd_extract_v2` at the 8192 floor (`Co-operative Education Program Assistant`, department filled). The residual lesson stands: the token floor is per-*prompt*, not per-model.
- ~~No `POST /resumes/{id}/reparse` route~~ — **built 2026-09-23 on `feat/resume-reparse`**: a failed or degraded résumé has a Re-parse button on its page; the reconciler measures a stall from `GREATEST(uploaded_at, reparse_requested_at)`. Residual: the résumés TABLE has no per-row control, only the detail page.
- **Residuals from the 2026-09-23 security audit of the résumé re-parse** (all low, recorded not fixed): (a) the reset nulls `parsed` BEFORE the retry runs, so a degraded row whose retry then fails lands `failed` with no parse output — acceptable because a degraded row is already excluded from ranking, but there is no undo (`resume_service.reset_for_reparse`); (b) each click resets `reconcile_attempts` to 0 and nothing in the app rate-limits, so a writer can spend GPU passes click-by-click — bounded by the in-flight 409 and a human click per cycle, same shape as `POST /jobs/{id}/reparse`; (c) neither re-parse route writes an `audit_log` row, unlike reveal/withdraw; (d) three writer sites in `worker/resume_tasks.py` still interpolate a raw `{exc}` into the now-rendered `failure_reason` (blob fetch, text extraction, embedding) — capped at 1000 chars, PII-free by the extractors' own error text today, but not pinned by a test.
- **Residuals from the 2026-12-08 review of résumé regenerate/replace** (recorded, not fixed): (a) Re-parse all re-queues every `failed` row on every click, because a failed row is always eligible and a stamp does not make it "already queued" ([resumes.py:754](../core/src/api/routes/resumes.py#L754), `resume_service.stamp_reparse_all`); (b) a Redis failure part-way through the enqueue loop strands the rows already stamped but not enqueued until a per-row Re-parse ([resumes.py:779](../core/src/api/routes/resumes.py#L779)); (c) the shortlist banner's "Regenerate" link points at a writer-only control, so a reader sees a link that does nothing for them ([shortlist_cards.html:103](../core/frontend/templates/shortlist_cards.html#L103)).
- `resume_parse_max_tries` has no upper sanity cap.
- **FU-7 decision 1 — LLM provider failover chain.** Genuinely useful now: a second Ollama host would let an `aria-gb10` outage fail *over* rather than fail *closed*.
- **`stub_llm` reads `request.json()` with no model validation** (measured 2026-09-17, stress build). Fine for its purpose — a throwaway load-test double — but worth knowing if it is ever reused for anything that matters. Recorded only, not a defect in the product.
- **Every export is anonymised, including on non-blind jobs** (design, not a bug): names become "Candidate A", email and phone are blank, regardless of the job's blind-review setting.
- **NIT, 2026-09-17 review** — `job_detail.html` uses both `job_id|default(job.id)` and the bare `job.id` for the same value in different forms on the page (e.g. [job_detail.html:228](../core/frontend/templates/job_detail.html#L228) vs the `url_for` calls around it); harmless (both resolve to the same string) but worth picking one spelling next time the template is touched.
- **NIT, 2026-09-17 review** — the role-filtered `GET /users?role=...` list (`user_service.list_users`, [core/src/services/user_service.py](../core/src/services/user_service.py)) includes deactivated (`active = false`) users alongside active ones; the hiring-manager-picker dropdown it feeds can therefore offer a deactivated account. Not acted on: the unfiltered admin listing has the same property by design (admins need to see deactivated rows to reactivate them), and narrowing only the filtered read would make the two reads inconsistent for no clear benefit yet.
- **NIT, 2026-09-17 review** — several new/renamed tests in this branch (`test_route_users.py`, `test_route_shortlist.py`, `test_shortlist_waits_for_projection.py`) use long, sentence-shaped names (e.g. `test_get_users_filtered_by_role_admin_403s_for_a_recruiter_session`); consistent with this repo's existing convention elsewhere in the same files, not a new pattern, but flagged as a style nit rather than silently normalised.

**Privacy / access**
- **TLS cutover (2026-09-15) creates three residuals** — see
  [docs/deploy/sfuai-ca.md](deploy/sfuai-ca.md) for the full topology:
  - Any SFU CAS user can authenticate; a first login by anyone other than the
    default admin creates an unbounded `users` row (NetID only, role `NULL`).
  - `:29500`/`:29800` stay published on `0.0.0.0` for `host.docker.internal` to
    reach them, so the API's `/docs` is reachable on the LAN port. (As of
    2026-09-15 the app itself also refuses to serve `/docs` at all when
    `CAS_ENABLED=true`, independent of this residual.)
  - `sessions.ip` records the nginx container's address, not the real client
    IP (uvicorn deliberately not given `--proxy-headers`, to avoid trusting
    `X-Forwarded-For` from a LAN peer that can reach `:29800` directly).
- **🔴 GitHub Support PII purge — still open, ~15 minutes of someone's time.** Real candidate résumés remain fetchable by SHA on a public repo. Deleting the branch did **not** stop GitHub serving them (tested, not assumed). Both `humanaxiom/` and `sfu-aria/` are public. This is the oldest unactioned item in the file and the only one with a live external exposure.
- The shortlist card's quick withdraw still collects no reason (`shortlist_cards.html:151-158`) — deliberate: a text input on every card is poor UX. Consequence: those withdrawals record `None`, so the audited reveal has nothing to offer for them. **Revisit if pilot users withdraw mostly from cards** — now checkable.
- Reveals are not rate-limited. The audit trail *is* the control (option C records access rather than preventing it), but nothing alerts on the pattern.
- **The shortlist's per-card one-shot tokens die past 32 cards** (measured 2026-09-09, security + review of the work-authorization fix). Each card mints a reveal AND a withdraw slot (`_mint_card_tokens`, [app.py](../core/frontend/app.py)) against `MAX_TOKENS_PER_SESSION = 64` ([csrf.py:66](../core/frontend/csrf.py#L66)), FIFO-evicted: at 35 cards 6 reveal tokens are dead, at 50 (`match_coarse_k`) 36 are — "Reveal identity" 403s on those cards. Raising the cap is not available (the 4093-byte cookie ceiling is pinned by a test), which is why the card's declaration control was put on the reusable page token instead of a third slot. Nobody has hit it: pilot shortlists are ≤10 today, but 35 résumés are parsed on one job and `shortlist_top_percent` defaults to 100. **Recommended fix when it is hit:** derive card tokens per session from one HMAC key plus a small consumed-set, so the cookie holds one secret instead of 2N.

---

# The next feature — ANSWERED 2026-09-02, and it is none of these three

> ## 🔴 The sponsor picked, so this menu is no longer the question.
>
> The DTO/CIO sent a requirements set on **2026-09-02** and answered all four of
> its open decisions the same day. The plan of record for what gets built next
> is **[SPONSOR_REQUIREMENTS_PLAN.md](SPONSOR_REQUIREMENTS_PLAN.md)**; work is in
> flight on `feat/sponsor-requirements`.
>
> This is exactly what [open item 2](#2-capture-what-the-four-users-hit) said
> would decide it — *"let the feedback channel pick"* — arriving from the person
> who owns the pilot rather than from a session's own judgement. Under
> `CLAUDE.md` §Economy 0 that outranks everything self-sourced.
>
> **What the sponsor asked for that none of these cards covers:** multi-candidate
> PDF splitting in-app, a candidate CSV roster, JD-by-URL (answered: port the
> Taleo import from `C:\repos\hris`), a hiring-manager requirements prompt,
> Canadian work-authorization screening, links to the source PDFs, and a
> notification when a long run finishes.
>
> Two of the sponsor's answers **changed shipped behaviour**, so they are not
> additive and are recorded here rather than only in the plan:
>
> * **A cover letter must no longer affect ranking** (§O3). `motivation` went
>   0.1 → 0.0 and the 10% moved to the manager's own requirements. The eval
>   corpus's `motivation` ordering control asserted the opposite and has been
>   **inverted** into `[cover_letter_neutrality]` (exact score equality).
> * **Ineligible candidates rank last with their metrics invalidated** (§O2) —
>   not hidden, not deleted, and never inferred from résumé text.

The three cards below stay **framed, not chosen**, as a menu for after the
sponsor's set. Each honours the non-negotiables: **offline-only** (inference on
`aria-gb10` over Tailscale — no cloud, ever), **evidence-backed** (never a number
without a cited source), **privacy-first** (PIPEDA/FIPPA; PII never embedded;
blind review opt-in per job since 2026-09-09, audited reveal when it is on).

> How to read a card: **Pitch → Why it's wow → Fits the thesis → Reuses → Next slice → Risks/decisions.**
> The gate discipline (TDD, three merge-blocking gates, `./scripts/verify.sh all`) applies to all of them.

## ⭐ 1. "Why this rank?" — the per-candidate defense pack

**Slice 1 is SHIPPED** ([ADR-031](adr/031-why-this-rank-defense-pack.md)): the
deterministic score-composition + verified-evidence panel on the shortlist entry
detail page. No LLM, no DDL, no scoring-math change. **Slice 2 is what remains.**

**Pitch.** One click on any shortlisted candidate opens a plain-language
explanation of *why* they sit where they do: each sub-score's contribution to
`score_final` (skill 0.40 · experience 0.25 · education 0.10 · seniority 0.15 ·
vector 0.10, blended structured 0.6 / evidence 0.3 / motivation 0.1), the actual
verified evidence quotes per requirement, what pulled them up vs down, and an
exportable, timestamped **decision-rationale record** for the file.

**Why it's wow.** It turns an opaque 0.78 into a defensible, auditable story —
the literal payoff of "evidence-backed ranking." It is the artifact a hiring
manager shows in a review and a compliance officer shows if a decision is ever
challenged.

**Fits the thesis.** Pure transparency; read-only; adds no new PII surface — it
*reveals* less than a raw reveal. Deterministic core straight from
`ScoreBreakdown` + `evidence`; the optional local-LLM narrative is grounded by
reusing the `verify_evidence` anti-fabrication discipline, and may only reference
verified quotes.

**Reuses.** `ScoreBreakdown`/`EvidenceObject`, `redaction.py`, the
ranking-metrics explainer's math, the reveal-audit sink, CSV/JSON export.

**Next slice.** The optional grounded-LLM narrative + PDF / timestamped
decision-rationale export.

**Risks/decisions.** Reverse-match scores top out at 0.9 (no motivation term), so
the panel must label which direction it is explaining — slice 1 handled this by
scoping forward-only (`shortlist_entry_explanation` accepts only a
`ShortlistEntry`), leaving ADR-009's residual open for reverse match. The
narrative must be **gate-proven** never to cite an unverified quote.

**Lowest risk of the three, and it extends exactly what HR just saw.**

## ⭐ 2. "Ask the pool" — natural-language, evidence-grounded candidate search

**Pitch.** A recruiter types plain English — *"senior backend engineers with
production Kafka who aren't over-qualified and submitted a cover letter"* — and
the local model maps it to a **structured filter/weight spec** over the
already-ranked, evidence-backed pool. The database executes the spec; results
come back as **cited candidates, never invented ones.**

**Why it's wow.** Conversational hiring search that is 100% offline and provably
grounded. No candidate data leaves the tailnet, and the model cannot hallucinate
a candidate because it only ever emits a *query spec*, not results.

**Fits the thesis.** The LLM is a **translator, not an oracle**: it outputs a
strict JSON filter over fields already in `resumes.parsed` / `MatchWeights` /
evidence status, validated by a pydantic schema. The ranking engine and SQL do
the selection. Blind-review redaction still applies to whatever renders.

**Reuses.** `LLMClient` + strict `chat_json`, the schemas, the ranking engine,
blind redaction, existing shortlist read paths.

**First slice.** Single-turn NL → `SearchSpec` (a new strict schema: must-have
skills, min/max years, education level/fields, has-cover-letter, over-qual bound,
sort key) → run as a filter over an existing shortlist, render cited matches.
Multi-turn refinement and "explain this filter" are slice 2.

**Risks/decisions.** Guardrails are the whole game: fail **closed** (ADR-029
pattern) when a valid `SearchSpec` cannot be produced; never free-text a WHERE
clause; a `ranking-evals`-style gate must prove a battery of NL prompts map to
the intended specs. Decide the expressible vocabulary up front. **Note the token
floor is per-prompt** — measure this one's budget with `model-check.sh` rather
than inheriting a literal.

**Highest demo impact, most new surface.**

## ⭐ 3. Policy Studio — ratify the "hiring policy written as decimals," live

**Pitch.** Turn the static policy-decisions register in
`docs/process/ranking-metrics-explainer.md` into an **interactive admin tool**:
adjust the ratifiable `MatchWeights` knobs (sub-score weights, over-qual curve,
recency banding, must-have-miss penalty, education field-relevance bar) and watch
a real requisition's shortlist **re-rank live**, each change annotated with its
register item and its adverse-impact caveat — then **ratify** a weight profile
with an audit trail and an owner.

**Why it's wow.** It makes "hiring policy as decimals" *governable* and tangible
— a leadership and compliance showpiece that closes the loop from the explainer,
which only *describes* the knobs, to actually owning them.

**Fits the thesis.** Extends configurable shortlist size (ADR-024), the
education-field knob (ADR-028) and the register. Admin-gated (ADR-025 role
model). Re-ranking is the existing engine run with a candidate `MatchWeights`, so
no scoring-math change and `ranking-evals` stays the guard.

**Reuses.** `weights_from_settings`/`MatchWeights`, the ranking engine, the
ratification register, the audit sink, the admin session gate.

**First slice.** A read-only "what-if" preview — admin picks a job, tweaks
weights, sees the shortlist re-ordered against a transient `MatchWeights` with
nothing persisted. Persist-a-profile and ratify-with-audit are slice 2.

**Risks/decisions.** Live re-rank calls stage 3 (LLM evidence) — cache it, or
preview structured-only first, to stay fast. Decide whether ratified profiles are
global or per-requisition. Never let the UI write a profile that fails the
`MatchWeights` sums-to-1.0 validator.

**The card that most directly answers "who owns this decision?" — the question
HR and the CIO will ask next.**

## Also on the table (one-liners)

- **Inclusive-JD linter** — pre-create, the local model flags exclusionary language or unrealistic requirements in a JD and suggests rewrites. Improves fairness at the top of the funnel.
- **Interview-question generator** — for a shortlisted candidate, generate targeted questions from the requirements whose evidence was *weak or missing*. Closes ranking → interview. **Merged (PR #113).** S4 (model-check profile) and residuals under §5.
- **Evidence highlighting** — render the résumé with matched evidence spans highlighted inline; visual, grounded, redaction-aware.
- **Human decision record** — capture accept/reject/hold separately from the algorithmic score, with reviewer, timestamp and job-related rationale, without altering source evidence. Makes "what did the human decide, and why did they differ?" reconstructable. See [CodeX/plan.md](../CodeX/plan.md) §7.
  **Built on `feat/decision-record`, not merged** (ADR-014 amendment, 2026-11-24). Residuals:
  - Rationale free text may identify a candidate on a blind job; the form shows a hint only ([_decision_panel.html:47-49](../core/frontend/templates/_decision_panel.html#L47)).
  - Reviewer names are visible on blind jobs ([_decision_panel.html:11](../core/frontend/templates/_decision_panel.html#L11)).
  - A 422 (e.g. too-short rationale) loses the typed text on redirect ([app.py:2111-2115](../core/frontend/app.py#L2111)).
  - No "differs from system" computation or decision packet yet; the snapshot is stored but never compared ([decision_service.py:132-135](../core/src/services/decision_service.py#L132)).
  - Conflicting reviewers resolve as later-wins, no approval step ([decision_service.py:28-34](../core/src/services/decision_service.py#L28)).
  - Idempotency is exact-match per reviewer ([decision_service.py:115-121](../core/src/services/decision_service.py#L115)).
  - The history query has no LIMIT ([decision_service.py:44-49](../core/src/services/decision_service.py#L44)).
- **Consent-erasure (ADR-026 §4 revoke-and-purge)** — the repo's first destructive PII operation; needs an HR decision on semantics plus its own security review before any code. Cross-listed under [open item 1](#1-operating-a-real-deployment).

---

## What the gates cannot see

Kept from the archived A7 analysis because it is operationally load-bearing, and
because three of these were learned the expensive way. The 21-instance taxonomy
itself is archived and **is not to be extended** — fix defects users hit, do not
audit for defects nobody has hit (`CLAUDE.md` §Economy 0).

The characteristic defect of this repository is **an invariant stated in a
comment, docstring, ADR or threshold file with nothing enforcing it.** Every
instance was invisible to a fully green suite. Four classes the gates are
structurally blind to, and the tool that sees each:

| Blind to | Seen by | Learned from |
|---|---|---|
| The browser → Flask → API seam (every frontend test mocks `api_client`) | `smoke.sh` | Its **first run** found ranking silently dropping every candidate |
| Stale deployment **state** — a fix that is correct, gated green, and has never applied to a row | `doctor.sh` | A correct fix that had not touched a single row 13 days later, because every row predated it |
| The **real model's** behaviour — the suite mocks the LLM everywhere, by necessity | `model-check.sh` | One `max_tokens` literal made the product unable to rank anyone |
| An **absence** — a form input that was never rendered, which no mutation of existing code can make appear | Running the product | *The test that plays both parts*: a test that supplies the input a user was meant to supply can never notice that no user can |

Mutation probing finds unenforced invariants; only running the product finds
uncollected ones. Both are needed — and `CLAUDE.md` §Economy 2 bounds the probe
to **one pass** precisely because the probe is load-bearing and the recursion is
what needed stopping.

---

## History

- [ROADMAP-2026-08-24-part-a-and-history.md](archive/ROADMAP-2026-08-24-part-a-and-history.md) — the closed Part A (A0–A7) with all measurements, mutation results and file anchors intact.
- [RESET-2026-08-24.md](archive/RESET-2026-08-24.md) — why the repo stopped building and went looking for a user. The diagnosis behind `CLAUDE.md` §Economy.
- [HANDOFF-2026-07-10-to-08-23.md](archive/HANDOFF-2026-07-10-to-08-23.md) — the 3,251-line predecessor handoff.
- [HR_DEMO_SCRIPT-2026-08-22.md](archive/HR_DEMO_SCRIPT-2026-08-22.md) — how the product was framed for the HR/CIO session.
- [EXTRACTION_PLAN.md](EXTRACTION_PLAN.md) — the frozen v1 plan of record (Phases 0–7, all shipped). Left in place: 44 ADRs link to it.
