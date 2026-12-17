# Web UI Guide

This guide covers the Stochastic Warfare web application -- how to start it, browse scenarios, run simulations, explore results, edit scenarios, and export data.

---

## Prerequisites

- **Python >= 3.12** with `uv` installed
- **Node.js >= 18** (v22 recommended)
- API dependencies: `uv sync --locked --extra api`
- Frontend dependencies: `npm --prefix frontend ci`

## Starting the Application

The web app consists of two servers: a Python API backend and a React frontend.

```bash
# Terminal 1: Start the API server
uv sync --locked --extra api
uv run --no-sync uvicorn api.main:app --reload    # http://localhost:8000

# Terminal 2: Start the frontend dev server
npm --prefix frontend ci
npm --prefix frontend run dev   # open http://sw-replay.localhost:5173
```

Open **http://sw-replay.localhost:5173** in your browser. The frontend proxies
`/api` to the local backend while preserving the browser's host and port.

### First replay sign-in

Open the **Map** tab or its fullscreen link. From the same installation
and database configuration as the API, run
`uv run --no-sync python -m api.replay_identity pair` and paste the code
into the sign-in form. With the native Linux Compose setup, use
`docker compose exec app uv run --no-sync python -m api.replay_identity pair`
instead. A wheel installation with the API dependencies also provides the
CLI but does not include the browser bundle.

The code is single-use and expires in five minutes. Pairing starts one local
operator session, replacing any previous one. **Sign out of replay** ends
the session; host-side `revoke-all` also cancels an unused pairing code.
The eight-hour lifetime is a maximum, not a delay before revocation: the
server checks each frame request. An open viewer rechecks on browser events
and periodically; remote revocation does not erase data already delivered.

Use the same viewer origin in every tab. Reserve `sw-replay.localhost`
exclusively for this installation on all ports: cookies are scoped by host,
not port. The browser needs writable site storage and Web Locks to
coordinate session changes; the code and session bearer are not stored in
JavaScript-accessible site storage. Stock HTTP pairing requires a genuine
loopback peer. Do not enable forwarded-header or private-network trust to
make a public deployment look local.

### Player access to stored frames

Use the host CLI with the **same database configuration** as the API. `pair`
is for the installation operator; use `pair-player` for a player. For example:

```bash
uv run --no-sync python -m api.replay_identity pair-player alice
uv run --no-sync python -m api.replay_identity pair-player bob
uv run --no-sync python -m api.replay_identity grant alice "$RUN_ID" blue
uv run --no-sync python -m api.replay_identity transfer alice bob "$RUN_ID" blue
uv run --no-sync python -m api.replay_identity revoke-grant bob "$RUN_ID" blue
```

Deliver each single-use code privately to its own player. The same
`POST /api/replay-auth/session` exchanges the code for a cookie. Use
separate cookie jars or browser profiles for distinct players. Re-pairing
replaces only that player's session when the new code is redeemed. Pairing
alone grants no frames.

Grants name an **exact replay ID and side**; use the side spelling in the
recorded replay. With just one granted side on that replay, the player can
GET `/api/runs/{run_id}/frames` without a query. If granted multiple sides,
specify `scope=SIDE_FOW&side=...`. Players cannot request operator frames.
`transfer` moves one grant between existing players in a single transaction.
`revoke-all` invalidates all stock sessions and unused codes and clears
player grants.

Open `/map/{run_id}` or the Map tab. Both viewers ask for the signed-in
player's granted sides for that replay. A single grant opens its map;
with several grants, choose a side. The player map plots recorded positions
and lets you step or scrub between ticks. It does not load the operator's
run detail, terrain, events, or overlays. With no grant it shows no map.

### Read the local replay audit

From the API installation, with the same database settings as the server:

```bash
uv run --no-sync python -m api.replay_audit show
# Native Linux Docker Compose:
docker compose exec app uv run --no-sync python -m api.replay_audit show
```

The command prints one JSON object per stored **frame access decision**:
`time` (whole UTC Unix seconds) and `decision` (`allow` or `deny`). No
output means no retained decisions. There is no browser or HTTP reader.
The log is separate from run history and sign-in credentials. It contains
no client addresses, archive or operator identifiers, URLs, or cookies.
Seven days is a **maximum** retention window. If the store is unavailable,
an otherwise permitted frame read fails with 503 before any archive read; an
existing denial stays denied. Keep the database and its private state
directories outside every public web root.

!!! tip
    The API server must be running for the frontend to load data. If you see "Connecting..." in the sidebar, check that the API server is running on port 8000.

---

## Navigation

The sidebar provides access to six main sections:

| Section | What It Shows |
|---------|--------------|
| **Scenarios** | Browse and search all available scenarios |
| **Units** | Catalog of all unit definitions across eras |
| **Weapons** | Catalog of weapon definitions |
| **Doctrines** | Catalog of doctrine definitions |
| **Runs** | Simulation run history and live tracking |
| **Analysis** | Batch Monte Carlo, A/B comparison, sensitivity sweeps, doctrine comparison |

The sidebar shows a connection indicator (green dot = connected) and counts of available scenarios and units. On mobile screens, the sidebar collapses into a hamburger menu.

### Dark Mode

A theme toggle button in the sidebar footer switches between light and dark mode. The preference is saved to `localStorage` and persists across sessions. Dark mode applies to all pages, components, and the tactical map.

---

## Scenario Browser

### List View

The default page shows all scenarios as cards. Each card displays:

- Scenario name and era badge (color-coded)
- Terrain type, duration, and side count
- Configuration-presence badges (EW, CBRN, Escalation, Schools, Space, DEW)

At the Phase 117 freeze, none of the 52 catalog source scenarios declares an
exact `school_config`, so the browser emits no School badge. Doctrine Compare
applies typed per-side variants at runtime without changing source YAML.

The 34 catalog scenarios whose typed summaries currently report
`current_engine_regression_evidence=true` appear first under **Current-Engine
Regression References**. That count is the current Phase 117 ledger result,
not a fixed product rule; filtering can reduce the visible group. The grouping
records only a regression role and does not claim historical validation or
predictive calibration. Open a scenario to see its ledger-backed
historical-validation disposition and claim-level limitations.

**Filtering and search:**

- **Search** -- type in the search box to filter by name
- **Era filter** -- choose an era from the select control
- **Sort** -- sort by name, duration, or era

### Detail View

Click a scenario card to see its selected configuration summary:

- **Terrain** -- terrain type, width and height in metres, and base elevation
  in metres when present
- **Weather** -- visibility in metres and wind speed in metres per second when
  present
- **Forces** -- per-side unit counts and unit-type lists
- **Optional configs** -- which subsystem configuration blocks are present
  (shown as colored badges; presence is not proof that every nested runtime
  option is enabled)
- **Historical Validation** -- the conservative ledger-backed aggregate
  disposition, regression-only notice, and each inventoried claim's intended
  use, event and metric scopes, reason codes, limitation, and accepted evidence
  reference when one exists

The three public dispositions are `Production Validated`, `Current-Engine
Regression Only`, and `Unsupported`. A production-validated aggregate applies
only to the accepted claim scopes shown; it is not a broader predictive claim.
The scenario detail API deliberately strips legacy `documented_outcomes` and
`sources` from the displayed configuration, because citations and authored
reference values are not verdicts. The current catalog contains zero
production-validated scenarios; the retained Phase 117 73 Easting study is a
completed `FAIL`, not accepted evidence.

**Actions on the detail page:**

| Button | What It Does |
|--------|-------------|
| **Run This Scenario** | Navigate to the run configuration page |
| **Download YAML** | Download the public configuration projection as YAML; authored `sources` and legacy `documented_outcomes` are deliberately absent |
| **Clone & Tweak** | Open the scenario editor with a copy of this scenario |

---

## Unit Catalog

The unit catalog page lists all unit definitions with key statistics.

**Filtering:**

- **Search** -- filter by unit name or type
- **Domain** -- Land, Air, Naval, Submarine, or Space
- **Era** -- Modern, WW2, WW1, Napoleonic, Ancient/Medieval

Click a unit to open a detail modal showing the full specification: weapons, sensors, communications, armor, speed, and signature profile.

---

## Running Simulations

### Submitting a Run

From a scenario detail page, click **Run This Scenario** to reach the run configuration page. Configure:

- **Seed** -- random seed for reproducibility (default: 42)
- **Max ticks** -- safety limit to prevent runaway simulations

Click **Start Run** to submit. A successful submission redirects to the new
run's detail page.

### Live Progress

While a simulation is running, the run detail page shows live progress via WebSocket:

- **Progress bar** -- tick advancement toward completion
- **Active units** -- per-side count whose serialized status is exactly
  `UnitStatus.ACTIVE`
- **Connection status** -- green (connected), yellow (reconnecting), red (failed)

If the WebSocket connection drops, the app automatically attempts reconnection with exponential backoff (up to 3 attempts). If reconnection fails, it falls back to polling the API.

### Run History

The **Runs** page shows the latest 50 past and current runs returned by the API
in a table:

- Scenario name, seed, status, created time, and completed time
- Status badges: pending (gray), running (blue), completed (green), failed
  (red), and cancelled (yellow)
- Click any row to view the run detail

---

## Run Results

After a simulation completes, the run detail page shows results across several tabs.

### Overview

- **Victory result** -- which side won and by what condition
- **Timing** -- simulation ticks and logical simulated elapsed duration
- **Force summary** -- total, active, disabled, and destroyed units per side

### Charts

The Charts tab renders four event-derived Plotly charts and, when the analytics
summary is available, four additional analytics charts:

| Chart | What It Shows |
|-------|--------------|
| **Force Strength** | Filled line traces of active units over elapsed seconds per side |
| **Engagement Timeline** | Engagement range over elapsed seconds, colored by hit/miss |
| **Morale Progression** | Step chart of morale state changes |
| **Event Activity** | Event counts in 10-tick buckets |
| **Casualty Breakdown** | Optional categorical casualty summary |
| **Engagement Summary** | Optional categorical engagement summary |
| **Suppression** | Optional suppression time series |
| **Morale Distribution** | Optional morale-distribution time series |

The event-derived charts use one page of up to 10,000 retained events. If
more rows exist, the tab says how many it loaded out of the retained total.
That notice does not describe the separately fetched analytics summaries.
A failed read is not reported as an empty run. If a refresh fails, the tab
identifies the previous page as cached. Use **Export Events CSV** for the
complete retained list.

The time-series charts share a `tick=N` cursor with the embedded and
fullscreen replay views. The categorical charts do not set a cursor. A chart
click uses the chart's displayed scale. A time axis uses the **run-average
seconds per tick**, not an observed timestamp at each point. The recorded
total duration is shown separately. If the scale is unavailable, Event
Activity plots counts by starting tick instead; its data table lists the
nonempty bins. Clicking a bin still selects its tick.

### Narrative

A text narrative of the battle, generated from simulation events. Controls:

- **Side filter** -- show events for one side or all
- **Style** -- full (detailed), summary (key events only), or timeline (chronological list)

Timeline lines show the tick and the recorded time if it is known. Older
events without a usable timestamp keep their tick; they are not assigned
today's date. Events in the same tick retain their recorded order.

### Map

The tactical map tab shows a 2D spatial visualization of the simulation. See [Tactical Map](#tactical-map) below for details.

### Export

The export menu (dropdown in the page header) provides:

| Option | Format | Contents |
|--------|--------|----------|
| **Export JSON** | `.json` | Full run result data |
| **Export Events CSV** | `.csv` | Complete paginated retained events (`tick`, `event_type`, `source`, and JSON `data` columns) |
| **Download Narrative** | `.txt` | Battle narrative text |
| **Print Report** | Browser print | Print-optimized summary with forces, narrative, and key statistics |

The download files are generated client-side from result, event, and narrative
data already requested from the API. The CSV is not a complete-export contract
for runs with more than 10,000 retained events.

---

## Scenario Editor (Clone & Tweak)

The scenario editor lets you modify an existing scenario and run it with your changes. Access it via the **Clone & Tweak** button on any scenario detail page.

### Layout

Two-column layout:

- **Left column** -- form sections for editing (scrollable)
- **Right column** -- terrain preview, configuration diff, then live YAML
  preview (sticky)

### Editing Sections

**General** -- name, duration (hours), era, date

**Terrain** -- width, height, cell size, canonical `base_elevation_m`, and the
five production `TerrainConfig` values: `flat_desert`, `open_ocean`,
`hilly_defense`, `trench_warfare`, and `open_field`

**Weather** -- visibility, wind speed, wind direction, temperature, cloud cover

**Forces** -- per-side panels with:

- Unit list showing type, count, and controls (+/- buttons, remove)
- **Add Unit** button opens the unit picker modal

**Unit Picker** -- modal with search, domain filter tabs, and era filtering. Click a unit to add it to the current side.

**Config Toggles** -- enable/disable optional subsystems:

| Toggle | Subsystem |
|--------|-----------|
| EW | Electronic Warfare (jamming, spoofing, ECCM) |
| CBRN | Chemical, Biological, Radiological, Nuclear effects |
| Escalation | Escalation ladder and political pressure |
| Schools | Existing exact unit assignments can be removed; adding them is disabled because the editor has no exact runtime-unit assignment builder |
| Space | Existing explicit Space configs can be removed; adding one is disabled because production requires catalog constellation IDs and the editor has no selector yet |
| DEW | Directed energy weapons |

Enabling EW or CBRN adds its explicit flag-bearing default. Escalation and DEW
add/remove presence-only `{}` blocks; Escalation currently uses runtime
defaults rather than authored tuning (REM-050), while DEW may be tuned only
with real `DEWConfig` fields. The editor explicitly refuses to invent School
or Space proxy mappings. Author schema-validated YAML with exact
`school_config.unit_assignments`, use typed Doctrine Compare for per-side
school variants, or use an already configured Space scenario with exact
constellation IDs.

Commander selection is also unavailable here because the metadata endpoint
does not expose the complete era-specific profile catalog. Existing canonical
`sides[].commander_profile` values are preserved; authoring requires a valid
profile on every side or none on every side.

**Calibration Sliders** -- fine-tune the exposed numeric and boolean
calibration controls. Examples include:

| Slider | Range | Default | Effect |
|--------|-------|---------|--------|
| Hit Probability Modifier | 0.1--3.0 | 1.0 | Scales all hit probabilities |
| Target Size Modifier | 0.1--3.0 | 1.0 | Scales target area in direct-engagement hit calculations |
| Morale Degrade Rate | 0.1--5.0 | 1.0 | Scales morale degradation speed |
| Thermal Contrast | 0.1--5.0 | 1.0 | Scales thermal sensor effectiveness |

### YAML Preview

The right panel shows the live YAML representation of your edited public
configuration after the terrain preview and configuration diff. It updates as
the editor reducer changes the configuration. Use **Copy** to copy it.

### Terrain Preview

At the top of the right panel, a small canvas shows an approximate terrain
visualization: terrain-type color fill, objective circles, and dimension
labels.

### Actions

| Button | What It Does |
|--------|-------------|
| **Validate** | Sends configuration to the API for pydantic validation; shows errors if invalid |
| **Run This Config** | Validates and submits the configuration; navigates to the run detail page |
| **Download YAML** | Downloads the edited configuration as a YAML file |

---

## Tactical Map

The tactical map provides a 2D spatial visualization of a completed simulation
run from its **Map** tab. A dedicated `/map/{run_id}` route also exists, but the
Map tab currently has no fullscreen button.

### Terrain

The map renders the terrain grid with colors for open, grassland, shrubland,
three forest classes, three urban classes, water, wetland, two desert classes,
snow/ice, and cultivated cover. Objective zones are outlined. When varying
elevation data is available, cell brightness is modulated by elevation.

### Units

Units are displayed as side-colored markers with domain-specific shapes:

- **Rectangle** -- ground
- **Triangle** -- air
- **Diamond** -- naval surface
- **Circle** -- other domains

The serialized production status values are Active, Disabled, Destroyed,
Surrendered, and Routing. Only Destroyed units receive reduced opacity and a
red X; Disabled units receive an orange slash. Clicking a visible marker opens
a snapshot sidebar with the fields available in that captured frame.

### Overlays

- **Engagement arcs** -- lines colored by hit/miss for events within ten ticks
  before or after the displayed frame. The current absolute-delta window can
  reveal a future arc; REM-049 owns causal replay correction.
- **Movement trails** -- uniformly translucent polylines over up to 20 prior
  replay frames
- **Sensor circles** -- when the "Sensors" toggle is on and a unit is selected, a dashed semi-transparent circle shows the unit's maximum sensor range

### Map Controls

The control bar above the map provides several toggles:

| Toggle | Effect |
|--------|--------|
| **Labels** | Show/hide unit ID labels |
| **Destroyed** | Show/hide destroyed units |
| **Engagements** | Show/hide engagement arcs |
| **Trails** | Show/hide movement trails |
| **Sensors** | Show/hide sensor range circle for the selected unit |
| **FOW** | Enable Fog of War view (see below) |
| **Morale** | Color markers by captured morale state |
| **Health** | Show captured health bars |
| **Posture** | Show posture abbreviations |
| **Suppression** | Apply captured suppression opacity |
| **Logistics** | Show captured fuel/ammunition bars |
| **Fit** | Reset zoom to the terrain extent |

Mouse world coordinates (easting/northing) are displayed when hovering over the map.

### Fog of War (FOW)

The FOW toggle is a limited operator-side marker filter. When active:

1. A side selector dropdown appears (e.g., Blue / Red)
2. Undetected enemy unit markers are omitted from the main marker draw loop
3. Friendly units (same side as selected) are always shown

This client filter does not filter movement trails, engagement arcs, hit
testing, a previously selected unit sidebar, or its sensor circle. It therefore
does not provide a complete side view even as a visualization. The toggle is
disabled for runs without detection data.

The frame client and TypeScript schemas support both exact
`PRIVILEGED_ENGINE` targeting evidence and an opaque `SIDE_FOW` projection.
The current main map request still omits those query parameters, receives the
API's privileged default, and applies its FOW view in the browser. That is a
useful operator/evaluator view, but it is not a player authorization boundary:
browser filtering cannot prevent a caller from requesting or inspecting the
underlying privileged response. REM-041 / Phase 128 owns both server-side
caller authorization and complete side-safe map projection/filtering before
this UI can be described as secure for opposing players.

### Targeting evidence

Phase 115 frames can retain the exact sensing-aware tactical decision used by
movement and ordinary direct engagement, including its disposition,
authorized standoff range, selected weapon/contact/fire-control evidence, and
post-movement revalidation. Privileged frames use ground-truth entity and
attachment identity for analysis. A directly requested `SIDE_FOW` frame uses
target-independent side-local ordinal track IDs and omits hidden identity. The
server and replay reader bind the stored payload's exact viewer side to the
requested side before exposing it. Older privileged-only frames cannot be
transformed into a trustworthy side projection after the fact.

### Playback Controls

The map includes a replay-frame scrubber and transport controls. Sparse source
frames may first be interpolated for display, so one step is one displayed
frame rather than necessarily one production tick:

| Control | Action |
|---------|--------|
| Play/Pause | Start or stop automatic playback |
| Step Forward | Advance one replay frame |
| Step Backward | Go back one replay frame |
| Speed 1x/2x/5x/10x | Set playback speed |
| Timeline Scrubber | Drag to a replay-frame index |

### Zoom and Pan

- **Mouse wheel** -- zoom in/out
- **Click and drag** -- pan the viewport

---

## Keyboard Shortcuts

Keyboard shortcuts are available while the tactical map has focus. There is no
in-app shortcut-help modal yet.

| Key | Action |
|-----|--------|
| `Space` | Play / pause playback |
| `Right Arrow` | Step forward one replay frame |
| `Left Arrow` | Step backward one replay frame |
| `1` | Set playback speed to 1x |
| `2` | Set playback speed to 2x |
| `3` | Set playback speed to 5x |
| `4` | Set playback speed to 10x |

Shortcuts are disabled when typing in input fields, text areas, or select elements.

---

## Analysis

The Analysis page provides four production-runtime tools for statistical
analysis. Completed results are accepted by the UI only when raw vectors,
seed/order consistency, terminal run records, roster/loadout/assignment
evidence, and runtime provenance pass the client-side semantic validators;
incomplete or internally inconsistent responses are shown as errors.

### Batch Monte Carlo

Run multiple iterations of the same scenario with different seeds to build statistical distributions:

1. Select a scenario
2. Set the number of iterations and base seed
3. Click **Run Batch**
4. View metric histograms, summary statistics, raw vectors, and reproduction
   provenance; the UI does not currently render convergence plots

### A/B Comparison

Compare two sparse calibration configurations of the same source scenario with
the same ordered seed sequence:

1. Select one scenario and provide labels and A/B override JSON
2. Set iteration count and max ticks. The UI fixes base seed to 42, family
   alpha to 0.05, and metrics to each listed side's destroyed count
3. View exact paired counts and differences, paired superiority, raw exact-sign
   p-values, Holm-adjusted p-values, and family-wise significance
4. Inspect both ordered raw-vector and production-provenance envelopes

### Sensitivity Sweep

Test how a single parameter affects outcomes:

1. Select a scenario and enter the parameter name
2. Enter explicit duplicate-free comma-separated values, iteration count, and
   max ticks. The UI fixes base seed to 42 and metrics to side destroyed counts
3. View an errorbar chart plus each point's raw vectors and runtime provenance

### Doctrine Comparison

Compare catalog doctrinal-school assignments for one selected scenario side:

1. Select one scenario, one side to vary, at least two catalog schools,
   iteration count, and max ticks
2. The UI creates one variant per selected school for that side, fixes base
   seed to 42, and requests win, side-destroyed, and tick metrics
3. Inspect per-variant raw vectors, assignments, and source/config/doctrine/
   loadout fingerprints. The UI does not define richer named policies or
   expose a commander-policy editor here

These analysis tools characterize current production behavior. They do not by
themselves establish historical validity; that requires a predeclared,
source-backed held-out envelope executed through the strict historical study
boundary. The [Phase 117 contract](../specs/historical-outcome-envelope-integrity.md)
defines that route; no catalog scenario currently has accepted production
historical-validation evidence.

---

## API Server Configuration

The API server is configured via environment variables (prefix `SW_API_`):

| Variable | Default | Description |
|----------|---------|-------------|
| `SW_API_HOST` | `127.0.0.1` | Bind address |
| `SW_API_PORT` | `8000` | Port |
| `SW_API_DB_PATH` | mode-dependent | SQLite database path |
| `SW_API_MAX_CONCURRENT_RUNS` | `4` | Max parallel simulation runs |
| `SW_API_CORS_ORIGINS` | `["http://localhost:5173"]` | Allowed CORS origins |
| `SW_API_DATA_DIR` | discovered | External scenario/catalog data root |
| `SW_API_FRONTEND_DIR` | discovered | Optional built frontend bundle |
| `SW_API_ARTIFACT_DIR` | mode-dependent | Generated application artifacts |
| `SW_API_MAX_STORED_EVENTS` | `50000` | Maximum retained events per run |
| `SW_API_DEFAULT_MAX_TICKS` | `10000` | Server default tick limit |

`ApiSettings` delegates these locations to the shared `ApplicationPaths`
resolver. `SW_API_*` values take precedence for the API process. The lower
application variables are `STOCHASTIC_WARFARE_DATA_ROOT`,
`STOCHASTIC_WARFARE_DB_PATH`, `STOCHASTIC_WARFARE_FRONTEND_ROOT`,
`STOCHASTIC_WARFARE_ARTIFACT_ROOT`, and
`STOCHASTIC_WARFARE_STATE_ROOT`. Relative configured roots are anchored to the
application layout, not the process CWD.

Checkout mode defaults to the repository catalog, `data/api_runs.db`, and
`artifacts/`. Package/external modes put mutable defaults beneath
`XDG_STATE_HOME/stochastic-warfare` or
`~/.local/state/stochastic-warfare`. Run history persists in the selected
SQLite database.

---

## Production Build

To build the frontend for production deployment:

```bash
cd frontend
npm run build     # TypeScript check + Vite production bundle
```

The built files are output to `frontend/dist/`. The API serves a discovered or
configured bundle when present; a separate static server may instead proxy
`/api`. Checkout/container deployments can supply the bundle. The Python wheel
and sdist deliberately exclude frontend sources and built assets.

## Generated API Transport Types

FastAPI's production `create_app().openapi()` document is the transport-shape
authority. The deterministic generator writes the tracked
`frontend/src/types/openapi.generated.ts` file:

```bash
uv run --no-sync python scripts/generate_openapi_types.py
uv run --no-sync python scripts/generate_openapi_types.py --check
```

CI runs the drift check before the Python partitions. Frontend API, map,
editor, analytics, and analysis modules use generated schema aliases for DTO
shape. Handwritten validators remain authoritative for semantic constraints,
discriminated unions, cross-field checks, and conservative rejection of
malformed persisted data; generation does not replace those checks.
