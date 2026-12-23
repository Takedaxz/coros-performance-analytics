# COROS Core Web App — Complete Inventory for UX/UI Redesign

> Baseline audit of all implemented functionality, user journeys, data displayed, and product concepts for the **COROS Core Web App (`frontend/` + `backend/`)**.
> Verified directly against source code on 2026-12-21.

---

## 1. Product Concept & Core Architecture

**COROS Core** is a self-hosted personal health and athletic performance analytics web app for COROS smartwatch users.

| Dimension | Web App Details |
| --- | --- |
| **Stack** | Next.js 16, React 19, TypeScript 5, FastAPI (Python 3.12), PostgreSQL 16, Redis 7 |
| **Data Model** | Self-hosted server DB; single-owner local installation (no user login wall) |
| **External Integrations** | COROS Training Hub API, COROS MCP (OAuth 2.0 + PKCE), Zepp (Direct / ZeppBridge / Terra), Open-Meteo weather, iCloud iCal, Multi-provider AI (Gemini, AgentRouter, OpenAI-compat), Web Search (Tavily / Brave / DuckDuckGo) |
| **Sync Mode** | Scheduled background sync (default every 15 min) + manual trigger on Dashboard (SSE progress stream) |
| **Theme** | Dark (default) / Light (`coros-theme` in `localStorage`) |

### Core Domain Concepts
1. **Data Provenance (`vendor` vs `app`)**: Vendor-supplied watch metrics (`*_vendor`) are never overwritten by app-computed estimates (`*_app`). Every ingested record tracks `source_type`, `source_hash`, and `parser_version`.
2. **Multi-Source Health Priority**: When Zepp is configured, Zepp readings take precedence for sleep, overnight HRV, resting HR, steps, and active calories; COROS fills gaps. Source attribution (`hrv_source`, `rhr_source`) is preserved.
3. **Training Hub Only for COROS Auth**: The backend deliberately uses `/account/login` (Training Hub / Team API) and never calls the COROS Mobile API login because doing so logs out the official COROS phone app.
4. **Human-in-the-Loop AI Calendar Writes**: The AI Coach can draft workouts (`create`, `create_batch`, `update`, `move`, `delete`) using structured tools, but every write requires explicit user confirmation in a review modal before calling COROS.
5. **Single-User Focus**: Designed for one athlete's personal training history, goals, documents, and AI coaching context.

---

## 2. Information Architecture & Navigation

### Sidebar (`Sidebar.tsx` — 5 sections, 9 routes)

| Section | Label | Route | Primary Purpose |
| --- | --- | --- | --- |
| Overview | Dashboard | `/` | Daily recovery, strain, sleep, VO2max, 7d summary, 52w heatmap, recent activities, PRs |
| Overview | Trends | `/trends` | Training volume, load/ACWR, steps, active calories, 4-week HR/distance/RPE distributions |
| Training | Activities | `/activities` | Searchable, filterable, paginated activity log with KPI strip |
| Training | *(sub-route)* | `/activities/[id]` | Full telemetry, route replay, splits/laps, strength sets/body map, weather, note, AI postmortem |
| Training | Training Plan | `/plan` | Monthly calendar (COROS or iCal), drag-drop reschedule, structured workout builder & library |
| Training | Fitness | `/fitness` | VO2max progression, running fitness sub-scores, thresholds, race predictions, pace zones |
| Recovery | Sleep & HRV | `/sleep` | HRV, RHR, sleep stages, restorative ratio, readiness trend, 1-year feeling heatmap & editor |
| Intelligence | Ask AI | `/ai`, `/ai/[sessionId]` | Persistent AI coaching chats, project folders, multi-provider models, attachments, calendar proposals |
| Data | Settings | `/settings` | Connections, athlete profile, goals, race documents vault, training notes & gym setup |

### Global Chrome
- **`Sidebar`**: Brand mark, 5 nav sections, inline theme toggle footer, smart persistence for last visited `/ai` thread (`coros_latest_ai_path`).
- **`PageTitle`**: Back button (`router.back()`) + title on all 9 pages.
- **`SyncButton`**: **Dashboard (`/`) only**; triggers `POST /api/sync/now` and renders live SSE progress toast with inline error/warning text.
- **`ThemeToggle`**: Used on Settings (`/settings`) header only (duplicates `Sidebar.tsx` theme toggle logic).
- **`DailyFeelingCheckIn`**: Global blocking `<dialog>` mounted on every route; auto-opens when `GET /api/feelings/today` returns `null` or fails (Escape disabled).

---

## 3. Complete Feature & Data Inventory

### 3.1 Dashboard (`/`)
- **Recovery & Strain Card**:
  - Two circular `ScoreRing` gauges: **Recovery** (`0–100%`, prefers Zepp app score when `hrv_source`/`rhr_source === "zepp"`, else vendor score) and **Strain** (`0–21`).
  - One-line status summary sentence.
  - **Daily Telemetry** 2×2 grid: Load (today + 7d total), Resting HR (delta vs baseline), Steps (with date), Active energy (`kcal`, with date).
- **Sleep Card (`SleepCard.tsx`)**: Date, main sleep duration, sleep quality score + status badge (`WAITING` / `POOR` / `FAIR` / `GOOD` / `EXCELLENT` / `ESTIMATED`), interactive stacked stage bar (Deep / REM / Light / Awake) with hover/focus popover showing duration & `%`, footer grid (Awake, Events count, Naps).
- **VO2 Max Gauge (`Vo2Gauge.tsx`)**: Current VO2max on `30–75` horizontal scale with marker dot, 30-day delta, Run fitness, 30d avg, updated date.
- **Weekly Activity Chart**: Recharts Mon–Sun bar chart showing **normalized relative bars (`0–100%`)** simultaneously for Distance (km), Duration, and Training Load; summary strip (totals, best day, active days `/7`); tooltip displays raw values + date.
- **52-Week Training Load Heatmap (`TrainingHeatmapPanel.tsx`)**: GitHub-style annual grid colored by sport (`strength` red, `swim` cyan, `run` green, `cycle` yellow, `other` gray) with per-sport alpha intensity scaling and CSS conic-gradient pie slices for multi-sport days. Auto-scrolls to newest week; hover tooltip shows date, load, sport pills, distance, duration; footer legend + pills (active days, streak status, total load).
- **Recent Activities Card**: Up to 5 cards linking to `/activities/[id]?sport=...` with sport icon, title, distance/duration, date/time; "View All" links to `/activities`.
- **Personal Records Card**: Sport-group toggle + 2-column grid (`1K`, `3K`, `5K`, `10K`, `Half Marathon`, `Marathon`, longest run, elevation gain) with duration/distance/elevation, pace `/km`, and date.

### 3.2 Activities Log (`/activities`)
- **Collapsible `Filters` Popover**:
  - Sport (`All`, `Run`, `Treadmill Run`, `Trail Run`, `Ride`, `Swim`, `Hike`, `Walk`, `Strength`, `Multisport`, `Other`).
  - Activity name search input.
  - Filter period (`All dates`, `Date`, `Week`, `Month`, `Year`) paired with `CustomDatePicker`.
  - Day of week (`Any day` or Mon–Sun).
  - Sort (`newest`, `oldest`, `duration_desc/asc`, `load_desc/asc`, `distance_desc/asc`).
  - Range steppers (`NumberStepper`): Duration (min), Training load, Distance (km).
  - `Clear` and `Apply filters` actions.
- **4 Summary KPI Cards** (totals for the current 25-row page only): Total Distance (`km`), Total Duration, Total Workload (`TL` + avg/workout), Energy Expended (`kcal` + count).
- **Activity List Cards**: Sport icon badge, title, 7 inline mini-metrics (Distance, Duration, Avg HR, Pace/Speed, Power, Calories, Load), date/time. Links to `/activities/[id]?sport=...`.
- **Pagination**: `Showing X to Y of Z`, `Previous` / `Next` buttons synced with `?page=`.

### 3.3 Activity Detail (`/activities/[id]`)
- **Identity Header**: Sport icon badge, display title, timestamp, inline **Open-Meteo weather** (condition, temp, feels-like, humidity, rain, wind).
- **Activity Metric Strip**: Pill metrics (duration, distance, pace/speed, HR, power, calories, load, EF, cardiac drift).
- **Telemetry Card**: Heart rate & Speed / Swim Pace chart.
- **Sport-Specific Visualizations**:
  - **Running**: Pace/Effort-Pace & HR zone distribution bars + **Running Dynamics** toggleable multi-metric line chart (Cadence, Pace, Effort pace, HR, Stride length, Running power, Elevation, Ground time, Stride ratio, Stride height).
  - **Cycling**: Power & HR zone distribution bars + **Bike Metrics** toggleable chart (Cadence, Speed, HR, Power, Elevation).
  - **Swimming**: **Swim Metrics** chart (Stroke rate, SWOLF, Distance/stroke) + active vs total swim pace.
  - **Strength**: **`StrengthBodyMap.tsx`** front/back anatomical SVG heat map by set volume + per-exercise cards with set tables (Set, Reps, Weight kg, Time, Rest, kcal) & total row.
  - **HYROX / Hybrid (`subsport 1200`)**: 8 station definitions (SkiErg, Sled Push, Sled Pull, Burpee Broad Jumps, Indoor Rower, Farmer's Walk, Lunges, Wall Balls).
- **GPS Route Overlay & Elevation Profile (`Map.tsx`)**: Dual-engine **Leaflet 2D / MapLibre 3D terrain**, Map/Satellite toggle, **Route Replay** (play/pause, scrubber, `1x`/`10x`/`25x`/`50x`/`100x` speed, progress line, animated marker, live pace/speed & HR popup), full-screen modal (`Esc` to close).
- **Laps / Splits / Triathlon Legs Table**: COROS phase labels (`Warm-up`, `Training`, `Cooldown`, `Rest`), interleaved pause rows, **interval HR recovery (`hrr_bpm`)** on rest laps, expandable segment detail with inline Recharts sparkline (HR, Pace, Power, Cadence) + 6 KPI metrics, summary total row.
- **Athlete Note Card**: Editable textarea (`maxLength={4000}`) + `Save note` button; fed directly into AI Coach context.
- **AI Performance Analysis Card**: Run / Re-run button, `WaveThinkingText` loading state, streaming Markdown/GFM/KaTeX postmortem persisted to `Activity.postmortem`.

### 3.4 Training Plan (`/plan`)
- **Header Controls**: **COROS / iCal source toggle**, `Today` button, Prev/Next month buttons.
- **Monthly Calendar Grid (7×N)**: Up to 2 color-coded sport pills per cell (`+N more` overflow), `+` quick-add button on non-past days (COROS mode), **drag-and-drop rescheduling** of future COROS workouts between days with toast feedback.
- **Selected Day Detail Sidebar**: Lists planned workouts with start time, summary, embedded **location map iframe** (iCal), workout notes, **`WorkoutStructure`** step viewer (with exercise demo video previews). COROS workouts include `Copy`, `Edit`, `Delete` actions.
- **Copy Workout Modal**: Date picker (`minDate=today`) + Copy action.
- **COROS Workout Editor Modal** (two tabs when creating):
  - **From library**: Search up to 30 saved COROS workouts, color-coded step structure bar, schedule native HYROX library workouts, delete from library, `Customize workout`.
  - **Create workout (Structured Builder)**:
    - Left settings pane: 9-sport icon grid, optional workout name, description (`0/200`), `Save to library` checkbox.
    - Right canvas: ordered workout steps + **Repeat blocks** (`Repeat N times` with nested sub-steps). Drag-and-drop reordering (`WorkoutDragHandle`) for top-level blocks and sub-steps.
    - Block types: `Warmup`, `Training`, `Rest`, `Cooldown`, `Repeat`.
    - Controls: `DurationInput`, `NumberStepper`, searchable **`ExerciseCombobox`** (strength thumbnails + 1s hover video demos from `s3.coros.com`), HR zone/basis BPM (`max_hr`, `lthr`, `reserve`), threshold pace calculation.
    - Footer totals via `/preview`: step/repeat count, estimated duration, distance, sport, `Schedule workout` / `Confirm edit`.
- **Delete Confirmation `<dialog>`**: Shared confirmation modal for library and scheduled workouts.

### 3.5 Trends (`/trends`)
- **Header**: Period `SingleSelect` (`7`, `14`, `30`, `60`, `90` days).
- **Training Volume (Stacked Bar Chart)**:
  - Metric pills: `Distance`, `Duration`, `Training Load`.
  - Multi-select sport filter pills: `Ride`, `Run`, `Swim`, `Strength`, `Others` (prevents deselecting the last sport).
  - Grouping: `Week`, `Month`, `Year`.
  - Custom Start & End `CustomDatePicker` (default 12 months back to Monday).
  - Tooltip shows per-sport breakdown, `TL/h` rate, `"To date"` marker, and total.
- **Training Load History**: Area chart + 7-day dashed moving average + `ChartInsightPill` (`7D Avg`, window `Avg`).
  - Interactive **ACWR badge** (`acute 7d / chronic 28d`) with hover popup showing Acute/Chronic values, gradient scale bar with live indicator dot, and 4 zone rows (`<0.80` Low Load, `0.80–1.30` Sweet Spot, `1.30–1.50` Overreaching, `>1.50` High Load).
- **Daily Steps & Active Calories**: Area charts + 7d MA + `ChartInsightPill`.
- **3 Distribution Panels (4 Weeks)** (Recharts donut + zone progress bars):
  - **Threshold Heart Rate (Z1–Z6)**: toggle `Training Load`, `Distance`, `Time`.
  - **Distance Zones (`0–5` to `40+ km`)**: toggle `Frequency`, `Training Load`, `Time`.
  - **Perceived Effort / RPE (1–5)**: toggle `Frequency`, `sRPE`, `Time` + rated coverage count.

### 3.6 Sleep & Autonomic Recovery (`/sleep`)
- **Header**: Period `SingleSelect` (`7`, `14`, `30`, `60`, `90` days).
- **4 `MetricCard` KPIs**: Overnight HRV (`ms`), Resting HR (`bpm`), Sleep Duration (`h m`), Restorative Sleep Ratio (`%` Deep+REM), each with delta vs prior 7-day avg.
- **1-Year Feeling Log Heatmap (52×7)**: Colored by 5 feeling levels (`very_low`, `low`, `okay`, `good`, `great`), hover tooltip with level & note, logged days & `% year coverage` pills. Clicking any past/today cell opens native `<dialog>` **Edit check-in modal** (5 feeling icons, optional note `maxLength=280`, Cancel/Save).
- **4 Historical Area/Bar Charts** (each with `ChartInsightPill`):
  - Heart Rate Variability + 7d SMA.
  - Sleep Stage Breakdown stacked bar chart (Deep, REM, Light, Awake, Nap).
  - Daily Readiness (`0–100%`).
  - Resting Heart Rate History + 7d SMA.

### 3.7 Fitness (`/fitness`)
- **3 `MetricCard` KPIs**: Estimated VO2 Max (`ml/kg/min`), Running Fitness Index, Cardio Fitness Age (years, computed via HUNT3 sex-based interpolation; prompts `"Select sex in Settings"` if null).
- **`FitnessScoresPanel.tsx`**: Horizontal progress bars (`Endurance`, `Threshold`, `Speed`, `Sprint`) + threshold grid (`LTHR`, `LT PACE`, `MAX HR`, `RUN LEVEL HR`).
- **Running Fitness Trend**: Toggleable multi-metric line chart (`Running fitness`, `LTHR`, `LT pace`).
- **VO2 Max Progression (12 Weeks)**: Area chart with latest value & change readout.
- **Race Predictor**: 6 cards (`1K`, `3K`, `5K`, `10K`, `Half Marathon`, `Marathon`) computed from `latestThreshold` with finish time & pace `/km`.
- **Training Pace Zones** (3 side-by-side cards): **Daniels Formula** (`@R/@I/@T/@M/@E`), **Friel Zones** (`Z1–Z5c`), **COROS Threshold Pace** (6-zone model `Z1–Z6`).

### 3.8 AI Coach (`/ai` and `/ai/[sessionId]`)
- **Split Layout**: Collapsible left AI sidebar + main chat pane.
- **Left Sidebar**:
  - **Projects (Folders)**: Create, edit (name, 24 icon keys, 8 hex colors), delete (confirmation dialog), expand/collapse.
  - **Sessions**: Drag-and-drop sessions into/out of project folders, inline rename, delete (confirmation dialog), per-session streaming indicator.
- **Landing State**: Time-of-day greeting + user nickname, composer, categorized starter prompt pills.
- **Active Chat State**:
  - Toolbar: **Export as Markdown**, **Print / Save as PDF**.
  - Messages: user bubbles (images, downloadable CSV chip, quote chip, delete exchange) & AI bubbles:
    - **`ThinkingAccordion`**: Parses `<think>` and `<tool-thought>` blocks via `answer-display.ts`.
    - **Tool usage pills** with hover tooltips (args, strength matches, knowledge snippets, calendar change summaries).
    - **Markdown + GFM + KaTeX math** rendering, scrollable tables, inline citations with favicons.
    - **Copy message**, **Retry response**, **text-selection quote popup** (`Ask about this` -> attaches excerpt chip).
    - **Calendar Change Review `<dialog>`**: Review `create` / `create_batch` (2–14) / `update` / `move` / `delete` proposals showing dates, sports, pool length, grouped repeat steps, HR BPM/pace targets, and exercise video icons; confirm or dismiss.
- **Composer Controls**:
  - **`AttachmentPopover` (`+`)**: Add images & CSV (<=1 MB), **Coaching knowledge** toggle, **Web search** toggle, **Deep research** toggle.
  - **`GeminiModelSelector`**: Multi-provider model dropdown (`Gemini Direct`, `AgentRouter`, `OpenAI-compat` e.g. KKU OKMD / Ollama / vLLM / LM Studio) with brand icons (`AIModelIcon.tsx`) and 5-min live model discovery cache.
  - Full-screen **Image Preview lightbox**.
- **16 Registered Coach Tools (max 12 calls per turn)**:
  1. `get_health_trend` (7/14/28/56d health, sleep, feelings)
  2. `get_activities` (date range, sport, name, 1–50 limit)
  3. `get_activity_detail` (laps, km splits, strength, swim, efficiency, weather, notes)
  4. `compare_activities` (2–6 activities)
  5. `get_training_plan` (iCal, <=90d)
  6. `get_scheduled_workout_details` (live COROS workout read)
  7. `search_strength_exercises` (fuzzy top-5 COROS catalog search)
  8. `get_fitness_history` (28/56/90/180d)
  9. `get_past_race_goals` (past race goals with results/notes)
  10. `search_coaching_knowledge` (20-file Markdown library, 10 topics, max 3 excerpts)
  11. `web_search` (Tavily -> Brave -> DuckDuckGo fallback)
  12. `propose_create_calendar_workout`
  13. `propose_create_calendar_workouts` (2–14 drafts)
  14. `propose_update_calendar_workout`
  15. `propose_move_calendar_workout`
  16. `propose_delete_calendar_workout`
- **Backend-Only AI Endpoint**: `GET /api/ai/briefing` generates a 200–350 word weekly briefing (not currently wired to a UI button).

### 3.9 Settings (`/settings`)
- **Connections (`#settings-connections`)**:
  - **COROS Account**: Email/password login (AES-256-GCM encrypted in DB) or Disconnect.
  - **COROS MCP**: OAuth 2.0 + PKCE popup flow for sleep stages & daily movement; polls status every 2s up to 120s.
  - **Zepp (`ZeppConnectionRow`)**: Provider status (`direct` / `zeppbridge` / `terra`), last sync timestamp, `Connect Zepp` (Terra widget flow).
  - Sync facts footer: Last successful sync, background interval (minutes).
- **Athlete Profile (`#settings-profile`)**: Auto-saves (600ms debounce). Fields: First/Last/Display name, Birthdate, Sex, Height (`cm`), Weight (`kg`), Body fat (`%`). Read-only HR summary: Max HR, Resting HR, Heart rate reserve, Threshold HR.
- **Race & Training Details (`#settings-coaching`)**:
  - **Training Goals**: Multi-goal CRUD list sorted by race date. Lifecycle badges: `Active`, `Archived`, `Recovery` (0–30d post-race), `Expired` (30d+ post-race), countdown days. Fields: Race/event, Date, Tier (`A–E`), Target time (`HH:MM:SS`), Actual result time & Race notes (past/recovery races), Weekly hours, Goal notes, linked ticket/confirmation file upload (<=20 MB).
  - **Documents Vault**: Private grid of uploaded PDF/images (<=20 MB), `PdfThumbnail` canvas preview, linked goal, size, delete button. Clicking opens modal with zoomable **`PdfViewer`** (fit/100%/zoom) or **`ImageViewer`** (25–400%), open in new tab, download.
  - **Training Notes**: Auto-saved textarea injected into every AI Coach conversation.
  - **Training Setup**: 6 gym equipment checkboxes (`machines`, `barbell_rack`, `dumbbells`, `cable`, `kettlebells`, `bodyweight`), Strength style (`balanced`, `machines_first`, `free_weights_first`), Default pool length (`m`).
- **Confirm Delete Modal**: Shared dialog for goals and documents.

---

## 4. All User Journeys

1. **First-Time Setup & Connections**: Configure `.env` -> start stack -> Settings -> connect COROS email/password -> connect COROS MCP (OAuth popup) -> optionally connect Zepp -> return to Dashboard -> click **Sync**.
2. **Daily Check-In & Morning Readiness**: Open any route -> global blocking Daily Feeling modal prompts if today is missing -> pick 1 of 5 feelings + optional note -> land on Dashboard -> check Recovery, Strain, Sleep, VO2max, 7d summary, and PRs -> drill into `/sleep` or `/trends`.
3. **Syncing Training Data**: Background loop runs every 15 min, OR user clicks **Sync** on Dashboard -> SSE toast shows live stage progress -> Dashboard refreshes; auth/sleep warnings appear inline.
4. **Filtering & Inspecting an Activity**: `/activities` -> open Filters popover -> filter by sport/name/period/weekday/duration/load/distance -> click row -> `/activities/[id]` -> review weather, 2D/3D/satellite route replay, HR/pace/zone charts, running dynamics/bike/swim metrics, laps & expandable sparklines (or strength body map + set table) -> save athlete note -> trigger streaming AI postmortem.
5. **Building & Rescheduling Workouts**: `/plan` -> toggle COROS/iCal -> click `+` on a future day -> pick from Library or build structured workout with repeats, HR/pace targets, and strength exercise videos -> save/schedule -> drag-drop future workouts to reschedule -> copy/edit/delete existing workouts.
6. **AI Coaching & Calendar Proposals**: `/ai` -> optionally create/select Project folder & thread -> pick AI provider/model -> optionally attach image/CSV or toggle coaching knowledge / web search / deep research -> ask question -> inspect thinking accordion & tool pills -> if Coach proposes calendar changes, review modal -> click **Confirm** (writes to COROS & re-verifies) or **Dismiss**.
7. **Exporting, Quoting & Pruning AI Chats**: Inside `/ai/[sessionId]` -> highlight AI text -> click `Ask about this` to follow up with excerpt -> delete individual user/assistant exchange -> export thread as Markdown or Print/Save as PDF.
8. **Historical Recovery & Feeling Editing**: `/sleep` -> switch period (7–90d) -> check HRV/RHR/sleep/readiness trends -> click any past cell on the 1-year Feeling Heatmap -> edit feeling & note -> save.
9. **Long-Term Trend & Fitness Analysis**: `/trends` -> switch metric (`Distance`/`Duration`/`Load`), sport filter pills, grouping (`Week`/`Month`/`Year`), custom date range -> hover ACWR badge -> inspect 4-week HR/distance/RPE donuts -> `/fitness` -> check VO2max, running fitness sub-scores, thresholds, race predictions, and Daniels/Friel/COROS pace zones.
10. **Managing Athlete Context, Goals & Race Documents**: `/settings` -> update profile, training notes, pool length, gym equipment, strength style -> add/edit race goals (A–E tier, target/result times, notes) -> upload race tickets/PDFs & link to goals -> preview inside `PdfViewer`/`ImageViewer`.

---

## 5. Current UX/UI Pain Points & Redesign Inputs

Grounded directly in the code audit — address these in the UX/UI redesign:

### Critical UX Issues
1. **Sleep page silent demo fallback (`frontend/src/app/sleep/page.tsx`)**: On non-OK API response, silently renders random `Math.random()` demo data and discards `isLoading` (no loading skeletons).
2. **Activities page swallows errors (`frontend/src/app/activities/page.tsx`)**: Failed fetches render `"No activities recorded"` with no error banner or retry button.
3. **Global blocking check-in dialog (`DailyFeelingCheckIn.tsx`)**: Blocks the entire app on every route until answered (Escape disabled), even when `/api/feelings/today` fails.
4. **Sync control buried on Dashboard only**: Users on Trends, Activities, Sleep, Fitness, or Plan cannot trigger sync from the header.
5. **Inconsistent confirmation dialogs**: `deleteCorosCreds` uses native browser `confirm()` and AI CSV limit uses `window.alert()`, while Goals/Documents/Projects use styled in-app modals.

### Information Display & Clarity Gaps
6. **Activities KPI strip shows page totals only**: Totals reflect the 25 items on the current page rather than the full filtered result set.
7. **Dashboard Weekly Activity chart hides scale**: Distance, Duration, and Load are normalized to `0–100%` on hidden Y-axes; users must hover tooltips to compare real numbers.
8. **Hardcoded `Asia/Bangkok` timezone drift**: Hardcoded in `DailyFeelingCheckIn.tsx`, `settings/page.tsx`, `context_builder.py`, and `coach_tools.py`, while other backend routes use naive `date.today()`/`datetime.utcnow()` or `UTC`.
9. **Weekly Briefing API is unexposed**: `GET /api/ai/briefing` exists in the backend with no UI surface.

### Code / Visual Cleanup Opportunities
10. **Orphan / unused web components**: `CoachingCard.tsx`, `CorosConnectionBar.tsx`, and `RacePredictorCards.tsx` (unused; `fitness/page.tsx` re-implements race predictions inline).
11. **Duplicated theme toggle logic**: `Sidebar.tsx` duplicates `ThemeToggle.tsx`.
12. **Backend config/security notes for redesign engineering**: `coros_mcp_tokens` stores tokens in plaintext in PostgreSQL; iCloud iCal URL is hardcoded in two backend files; `app_secret_key` has an insecure default; `sync_routes.py` keeps `_sync_events` in memory without pruning; `ImportJob` / `tcx_parser.py` / `AIOutput` have no active routes.

---

## 6. Appendix — Backend API & Database Summary

### API Route Groups
- **`/api/health`**: Liveness check.
- **`/api/sync`**: `POST /now`, `GET /stream` (SSE), `GET /status`, `GET /events`.
- **`/api/zepp`**: `GET /status`, `POST /connect` (Terra), `POST /sync`.
- **`/api/dashboard`**: `summary`, `training-load`, `training-volume`, `fitness-trend`, `running-fitness`, `personal-records`, `training-distributions`, `weekly-hr-zones`, `daily-health-trends`.
- **`/api/activities`**: list with filters/sort/pagination, `GET /{id}` (lazy FIT + weather + laps/splits/strength/swim), `PUT /{id}/note`, `GET /{id}/records`.
- **`/api/feelings`**: `GET /today`, `GET /`, `GET /{date}`, `PUT /{date}`.
- **`/api/ai`**: `ask`, `ask/stream`, `briefing`, `postmortem/{id}`, `postmortem/{id}/stream`, `models`, `projects` CRUD, `sessions` CRUD, `sessions/{id}/messages`, `sessions/{id}/ask/stream`, `sessions/{id}/exchanges/{user_msg_id}` delete.
- **`/api/training-plan`**: `events` (`ical|coros`), `today`, COROS workouts (`preview`, `create`, `get`, `update`, `duplicate`, `move`, `delete`), library (`list`, `get`, `schedule`, `delete`), `exercises`, `exercise-videos`.
- **`/api/settings`**: `sync-config`, `status`, `coros-credentials` CRUD, `profile` GET/PUT, `goal`, `goals` CRUD + toggle, `documents` CRUD + file serve.
- **`/auth/coros-mcp`**: `connect`, `callback`, `status`, `DELETE /`.

### PostgreSQL Database Tables (22 models)
- **User & Context**: `users`, `devices`, `goals`, `documents`, `app_settings`, `coros_mcp_tokens`.
- **Activities**: `activities`, `activity_records`, `activity_laps`, `activity_pauses`.
- **Health & Recovery**: `daily_health`, `sleep_sessions`, `daily_feelings`, `fitness_estimates`, `zepp_connections`, `zepp_health_days`.
- **AI Coach**: `chat_projects`, `chat_sessions`, `chat_messages`, `ai_outputs` (unused).
- **Sync & Ingestion**: `sync_events`, `import_jobs` (unused).
