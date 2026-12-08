# Headstart 0.5 Beta: first design review

Local build only: run from source, with no installer, Mac app, tag or push. Every screen below comes from made-up sample data (the `(sample)` companies, "Pat Example"); none comes from a real profile. To regenerate the screens and `checks.json`:

```bash
cd ../headstart-v05-dev && PLAYWRIGHT_BROWSERS_PATH=… ../headstart-public/.venv/bin/python screens.py
```

The script copies the sample home to a temporary folder and adds the states this review needs:
- four drafted packets, one with a disputed claim;
- a saved role and a snoozed role;
- an application with a confirmed submission, a reply to confirm and an interview tomorrow.

It then serves the dashboard on a spare port, with no worker, scanner or phone pushes, and captures:
- the key screens at 1280, 800 and 390 CSS pixels;
- a reflow check at 320 px and a 640 px check (200% zoom);
- the keyboard order from the top of Today;
- a reduced-motion check.

Owner decisions this build follows (from the brief's "Decisions for the owner"):

| Decision | Answer | Where it shows |
| - | - | - |
| First pilot cohort | Active applicants | Today leads with the next action on live applications; Jobs leads with ready packets |
| Phone | Read and triage; editing and approval stay on the desktop | Phone sessions can save, skip, snooze, archive and handle replies. Edits, approval, prefill and search changes are refused with a clear message (`security.REMOTE_TRIAGE`) |
| Provider defaults | Free or plan options first; paid keys under "costs extra"; untested options say so | Setup → AI |
| Optional features | No answer yet, so nothing is demoted, moved or switched off | Gaps, Insights and More stay in the nav. Retirement proposals are at the end of this review |

---

## 1. Annotated key screens

### Today: one next action, then the rest in order
| 1280 | 800 | 390 |
| - | - | - |
| ![](today-1280.jpg) | ![](today-800.jpg) | ![](today-390.jpg) |

1. **One "Next" card** with its reason ("Why this first: An interview within a day comes first"). The order is fixed: interviews within a day, replies to confirm, submissions to confirm, packets with disputed lines, packets to review, approved applications to submit, later interviews, follow-ups, then new leads (`today.RANK`).
2. **Headings name the employer and version**, in the brief's words:
   - "Fabrikam Care (sample) packet v1: one line to check", whose action is **Jump to first claim**. It opens the packet scrolled to that line.
   - "Woodgrove Clinics (sample): version 1 can be reviewed and approved", whose action is **Review and approve version 1**.
3. **At 390** the top nav becomes a bottom bar with five labelled destinations. The page stays one column, and no action bar competes with the nav.

### Jobs: new, saved, snoozed, archived
| 1280 | 800 | 390 |
| - | - | - |
| ![](jobs-1280.jpg) | ![](jobs-800.jpg) | ![](jobs-390.jpg) |

1. **Each row has one reason and one state.** Fit reason: "Good fit: discovery and integrations line up; no sales-team time". The state uses the brief's labels: "Version 1 can be reviewed and approved", "One claim needs your check", "Review the updated version".
2. **Row actions:** Save, Snooze (a native disclosure with a date picker) and Archive. Each is at least 44 px tall and carries an accessible name with the role and company. Archive offers Undo.
3. **View links** (New / Saved / Snoozed / Archived) show counts. Snoozed appears only when something is snoozed. *Fixed in this review:* at 390 the links wrap instead of scrolling out of sight.
4. *Fixed in this review:* at 390 the filters sit in one scrolling row, and ticking one applies it at once. The **Apply** button is still there when scripts are off.

### Job workspace: a disputed claim
| 1280 | 800 | 390 |
| - | - | - |
| ![](job-disputed-claim-1280.jpg) | ![](job-disputed-claim-800.jpg) | ![](job-disputed-claim-390.jpg) |

1. **Header:** title, company, location, fit and freshness. Below it, Save / Skip / Archive, "I applied on my own" and "Snooze until a date".
2. **Packet tab badge** counts the lines to check.
3. *Added in this review:* a **"1 line to check before you can approve version 1"** summary. It is a `nav` landmark that links to each flagged line by name ("Regional Health Network, bullet 1") and shows the reason. An entry disappears when its line is confirmed, edited or removed.
4. **The flagged line** has Edit, **Suggest a rewrite** (task-specific help) and its career-bank sources.
5. **The approval bar names the exact version** ("Approve version 1"). It says why approval is unavailable ("Approve becomes available when the fact check passes"). Regenerate with notes is beside it.

### Job workspace: match explanation (experiment 1)
| 1280 | 390 |
| - | - |
| ![](job-overview-explanation-1280.jpg) | ![](job-overview-explanation-390.jpg) |

- There are three groups: **Requirements met**, **Uncertain** and **Could rule it out**. Each item quotes the posting and the career-bank fact where one exists.
- The card is labelled an estimate: "not a judgement of whether you qualify".
- **Explain this requirement** (experiment 2) appears on every item that is not met. It shows what would be sent before anything is sent.
- **Skip this job** and **Change my search** are separate buttons. A search change is shown as the exact proposed change, and the role stays in the list.

### Apply kit: manual first
| 1280 | 390 |
| - | - |
| ![](apply-kit-1280.jpg) | ![](apply-kit-390.jpg) |

- The page says which version it is and whether that version is approved. This sample shows the **stale approval** state: "Version 1 changed after you approved it…". Its link goes to the review, and the manual kit still works.
- Draft files carry DRAFT in their names until approval.
- Every field has a Copy button. Prefill is optional and below the kit.
- *Added in this review:* when no browser can be driven on this computer, the prefill box is replaced by "**Use the manual kit for this form.**" with **Open the employer's application**. This reads a remembered probe and never launches a browser on page view.

### Application timeline and a reply to confirm
| 1280 | 800 | 390 |
| - | - | - |
| ![](application-timeline-1280.jpg) | ![](application-timeline-800.jpg) | ![](application-timeline-390.jpg) |

1. *Moved in this review:* **"A reply to confirm"** is now first in the Track tab, because it is the only item there that waits on the person. It shows the evidence (sender, date, how it was read, confidence and the quoted email). Its actions are Confirm: interview / Dismiss / Confirm a different outcome, plus Choose a different application when there is more than one.
2. **The timeline lists only what the person did or confirmed**, then what comes next. The footnote says that a site's confirmation page is not a submission until the person confirms it.
3. *Fixed in this review:* the "Next" interview row no longer prints the date twice.
4. The Interviews list has Prep / Write the debrief / Debrief (saved). The Offer card compares with other offers when there is one.

### Applications, setup, sample, settings, system
| Applications 1280 | Applications 390 |
| - | - |
| ![](applications-1280.jpg) | ![](applications-390.jpg) |

Rows read "Submitted on Dec 7 · interview · …" and open the application timeline.

| Setup start 1280 | Setup start 390 | Setup watch 390 |
| - | - | - |
| ![](setup-start-1280.jpg) | ![](setup-start-390.jpg) | ![](setup-watch-390.jpg) |

Setup has two paths:
- **Watch for jobs:** about two minutes; no resume, AI or phone needed.
- **Prepare an application:** about fifteen minutes.

"Look at a sample first" opens a walkthrough in which every card is tagged *Sample*:

| Sample 1280 | Sample 390 |
| - | - |
| ![](sample-1280.jpg) | ![](sample-390.jpg) |

| Settings 1280 | System → Access 1280 | System → Access 390 | Sources health 1280 |
| - | - | - | - |
| ![](settings-1280.jpg) | ![](system-access-1280.jpg) | ![](system-access-390.jpg) | ![](sources-health-1280.jpg) |

- System keeps diagnostics, backup and restore, signed-in devices, "turn off phone access" and recovery.
- Sources shows coverage ("N of M boards read completely"), a health column per board (ok / search only / partial / stale / failing / unread) and **Open the board yourself**.

---

## 2. Reflow, zoom, keyboard and motion

All of these come from `checks.json`, produced by `screens.py` against the sample data.

- **320 px reflow:** 26 pages, including every Jobs view, the job tabs, the apply kit, Applications, the setup steps, Settings, System, Gaps, Insights, More, Replies and Interviews.
  - No page scrolls sideways.
  - No content sticks out of its column, apart from items inside tab bars that scroll on purpose (those fade at the edge and are reachable by keyboard).
  - *Fixed in this review:* the Jobs and Applications view links clipped at 320; they now wrap.
- **200% zoom (640 px):** the same 26 pages all pass.
- **Keyboard from the top of Today:**
  - The order is Skip to content → Headstart → Today → Jobs → Applications → Gaps → Insights → More → Open prep (the Next action) → See all jobs → each queued item in order.
  - The logo letter is `aria-hidden`, so the brand link is announced as "Headstart".
  - Job tabs use tab and tabpanel roles, with arrow-key movement and focus return. A hash such as `#line-exp-…` opens the tab that holds that element and scrolls to it.
- **Reduced motion:** with `prefers-reduced-motion: reduce`, Today has no animations or transitions longer than 50 ms (`app.css`, `themes.css` and `layout.css` each have a reduced-motion block).
- **Touch targets:** row actions, filters and tab buttons are at least 44 px tall.

**Not covered here** (these need a person or another environment):
- a real screen-reader pass (VoiceOver or NVDA);
- embedded WebViews (no app build in 0.5);
- light and dark themes other than the default Glass theme;
- text-only resize (browser zoom was checked, not text size alone);
- touch on a real phone.

---

## 3. Route map: before (0.4.0 at `9e92e81`) and after

161 routes before, 183 after. **None removed.** Every bookmark, notification link and query parameter from 0.4 still resolves.

| Added in 0.5 | Purpose |
| - | - |
| `GET /jobs`, `GET /jobs/watchlist` | Jobs destination and its watchlist (the old inbox at `/` and `/sources` stay as they were) |
| `GET /applications` | Applications destination (`/pipeline` and its filters still work) |
| `GET/POST /setup/start`, `GET/POST /setup/watch`, `GET /setup/demo` | Short setup: two paths, plus a sample walkthrough |
| `POST /job/{id}/save`, `/snooze`, `/archive`, `/restore` | Private save, snooze, archive and undo |
| `POST /search/change` | "Change my search", kept separate from Skip |
| `POST /job/{id}/duplicate/{other}` | "Different roles" or "Keep the other"; nothing is merged unless chosen |
| `POST /job/{id}/answers/used` | Record which answers went into a submitted form |
| `POST /job/{id}/suggest`, `POST /job/{id}/explain-requirement` | Task-specific help; saves nothing |
| `GET /system/diagnostics`, `POST /system/recover`, `POST /system/imports/clear` | Diagnostics and recovery in System |
| `POST /devices/{session}/signout`, `POST /devices/remote/off` | Signed-in devices and turning off phone access |

Changed in place, with the same paths and compatible parameters:
- `/job/{id}/submitted` takes `own` and `applied_on`.
- Reply actions take `back` (only `/job/…` paths are honoured).
- `/pay` takes `job_id`.
- `/setup` now leads to `/setup/start`.
- The `/today/review` deck no longer has an approve control; approval happens only in the job workspace, against a named version.

---

## 4. State and action matrix (the brief's table)

| Condition | Label shown | Primary action | Where |
| - | - | - | - |
| First search has no source | Choose where to look | Add employer / Add a job | Jobs empty state, Today |
| Source check in progress | Checking N boards | View watchlist | Jobs empty state during the first scan |
| Source unavailable | {Company}'s board needs a manual check | Open careers pages | Setup, Sources (health "failing") with Open the board yourself |
| New match, criteria uncertain | Location needs a check | Open the role (posting and explanation) | Jobs row |
| No model connected | Drafting is off: use the manual kit / read the posting, or connect AI | Use the manual kit or check AI | Jobs row, Today |
| Draft queued or interrupted | Draft queued / Draft paused: {reason} | Retry on the job (reason shown) | Jobs row |
| Role ready, not yet checked | Packet v2 needs review | Review packet | Jobs row, Today |
| Evidence in dispute | One claim needs your check | **Jump to first claim** | Jobs row, Today, packet summary |
| Verified, still unapproved | Version 2 can be reviewed and approved | **Review and approve version 2** | Jobs row, Today |
| New or edited revision | Review the updated version | Show changes (`/job/{id}/diff`) | Jobs row, Today, apply kit |
| Browser unavailable or unsupported | **Use the manual kit for this form.** | Open the employer's application | Apply kit |
| Form partly filled | 3 fields filled. Review before submitting | Open the apply kit | Jobs row, Today; the kit gives the full count |
| Confirmation suggested | The site appears to show a confirmation: confirm submitted | Confirm submitted | Today, apply kit (never recorded on its own) |
| Confirmed application | Submitted on Dec 7 | Open application timeline | Applications row → Track tab |

Each label is covered by a test:
- `tests/test_wp1_workspace.py::test_each_packet_state_has_its_own_words_and_action`
- `test_rows_carry_one_reason_one_state_and_explicit_unknowns`
- `tests/test_task_help.py::test_today_jumps_straight_to_the_first_disputed_line`
- `tests/test_render_recovery.py::test_the_apply_kit_says_to_use_the_manual_kit_when_no_browser_is_available`

---

## 5. First-use, offline, blocked and returning states

| State | What the person sees |
| - | - |
| First use, nothing set up | `/setup/start`: two paths with honest times. The sample walkthrough is available; nothing on a sample card is real. |
| Watching without credentials | `/setup/watch` needs a role, a place and one employer or one job link. There is no resume, AI, phone or password. |
| No AI | Jobs rows say "Drafting is off". Today offers "Prepare applications". The help buttons answer 409 with the manual route ("Edit the line yourself", "the posting's own words"). |
| AI limit reached | Insights → "Today's AI limits" says when Headstart's own caps reset (local midnight). Queued work starts again by itself; a provider's limit backs off. |
| Offline or the board failing | The board's health turns "failing", with its last error and next retry (Retry-After is respected). Roles are never closed by failed, partial or out-of-scope reads. |
| No browser | PDFs fall back to DOCX and are rebuilt when a browser returns. The apply kit shows the manual-kit state. |
| Blocked claim | Approval is disabled with its reason; the packet summary lists each line to fix. |
| Phone | Read and triage only. A desktop-only action gets a page saying "Approving, editing, prefill, Setup and settings are on the computer running Headstart" instead of failing silently. |
| Returning user, 0.4 profile | No data is migrated destructively: new columns and tables are additive, and applications recorded before 0.5 show as "Applied (recorded before 0.5)". Old bookmarks keep working. |

---

## 6. Implementation sequence and rollback points

The changes are uncommitted. Each step is saved as its own patch in `headstart-v05-dev/patches/`, with the tree hash after it. To roll back to any point, reverse-apply the later patches in reverse order (`git apply -R 11-… 10-… …`).

| # | Patch | Work package | Files |
| - | - | - | - |
| 01 | `01-a1-approval-revision.patch` | A1: versioned approval tied to an exact revision | 18 |
| 02 | `02-wp0-workflow-corrections.patch` | WP0: no deck approval, nav names, polling focus, honest empty and status copy, launch destination | 21 |
| 03 | `03-a2-prefill-plan.patch` | A2: prefill shows its plan and types nothing until confirmed | 17 |
| 04 | `04-b-outbox-and-task-recovery.patch` | B: outbox and task recovery | 15 |
| 05 | `05-c1-backup-restore.patch` | C1: backup and restore | 8 |
| 06 | `06-c2-privacy-and-access.patch` | C2: privacy, devices, phone triage limits | 22 |
| 07 | `07-wp1-workspace.patch` | WP1: Today, Jobs, Applications, short setup, explanation, saved roles | 25 |
| 08 | `08-wp2-after-applying.patch` | WP2: timeline, replies in place, interviews, offers, duplicates, "applied on my own" | 12 |
| 09 | `09-f-ai-cost-and-search.patch` | F: AI accounting and holds, closure safety, coverage, render speed, eval harness | 30 |
| 10 | `10-task-specific-help.patch` | Experiment 2: Explain this requirement, Suggest a rewrite | 9 |
| 11 | `11-design-review-fixes.patch` | This review: line-to-check summary, Jump to first claim, verified/stale/partly-filled/no-browser states, reply first in Track, reflow fixes | 15 |

Benchmarks (in `docs/bench/`):
- **Render, when the document does not fit:** 784 → 285 ms, with browser launches cut from 3 to 1.
- **Render, when it fits:** 278 → 275 ms.
- **Pages:** at 5,815 jobs every page is under 15 ms at p90.
- **Deterministic fact-check eval:** catches 6 of 8 unsupported lines, with 0 false alarms. The two misses are a warn-level letter line (by design) and one semantic claim left to the AI check.

---

## 7. Five pilot tasks and where they happen

| Task | Path |
| - | - |
| Start watching without credentials | `/setup/start` → Watch for jobs → `/setup/watch` → Jobs |
| Choose between two roles with a tradeoff | Jobs rows (reason and state) → Overview explanation → Save one, Skip the other with a reason, or Change my search |
| Resolve one disputed claim and approve the exact version | Today "Jump to first claim" → the line → Edit / Suggest a rewrite / confirm → "Approve version N" |
| Apply manually with prefill unavailable | Apply kit → Copy fields, download the files → Open the employer's application → Confirm submitted |
| Log a submitted application and find interview prep | "I applied on my own" with a date → Applications → Track → Interviews → Prep |

The pilot targets (8 of 10 people for each) need real participants and are not measured here.

---

## 8. Retirement proposals (owner decision; nothing changed)

The brief asks for evidence of use before anything is retired, and the owner has not yet said which optional features have users. So these are proposals only. Each keeps records readable and exportable, and keeps old links working through a redirect or legacy view.

1. **Navigation: four destinations (Today, Jobs, Applications, Settings) vs. today's six.**
   - Gaps, Insights and More would move to an index under Settings, with their routes kept.
   - Check first whether anyone opens Gaps or Insights weekly.
   - The change would affect discoverability only, with no data change.
2. **The `/today/review` deck.** It no longer approves anything (WP0). It could become a redirect to the review queue in the job workspace (`?queue=review` already keeps the queue's place). Keep the route.
3. **The old inbox (`/`) and Sources as separate entry points.** Jobs and Jobs → Watchlist now cover them. Proposal: keep the routes, and drop their nav entries once they are no longer reached from the nav.
4. **Default quota treatment in drafts.** This was named in the brief's first pilot. Proposal: stop emphasising quota and revenue figures by default unless the career bank holds them. It needs an eval run to compare.
5. **Experimental provider promotion.** This is already handled in Setup: free and plan options first, paid keys under "costs extra", untested options labelled. Proposal: no further change.

Each would need the brief's checks: list the routes, data, scheduled tasks, configs and exports; test a profile with the feature on and one with it off; never silently turn off an active connection or reminder; test rollback.

---

## 9. Owner blockers and open items

- **Real-AI eval run:** `tools/eval_v05.py --engine configured` sends the made-up corpus to the connected provider and costs money. It has not been run.
- **Pilot sessions:** the 10-person targets need people.
- **Screen-reader and real-phone checks:** see section 2.
- **Optional-feature usage:** needed before any proposal in section 8.
- **Out of scope for 0.5 local:** Mac or Windows app builds, signing and notarisation, WebView checks, tags and releases (section D of the implementation brief).
