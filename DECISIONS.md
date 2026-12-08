# Burial Planner (beta) — implementation decisions

Deviations from and judgement calls on the Burial Planner design
specification (`burial_planner_spec.md`, v0.3), one line of rationale each,
so they can be reviewed alongside the code. Spec section references in
brackets.

> **The v0.3 specification is not in this repository.** This file is the
> authoritative record of how the Burial Planner is meant to behave; the
> `[§n]` references and "the spec" below point to that external document
> and are kept for traceability only. Record new design decisions here.

## Deviations from the spec

- **[§8] `bp_plan` gains a `params_json` column** for the plan-level
  post-processing parameters (min section length, sliver tolerance, coarse
  step, refine tolerance) — the spec defines these params (§10 Tab 4) but gave
  them no home before the first `bp_generation` row exists.
- **[§12.4] Candidates = scope − excluded − insufficient-information** (the
  spec's formula omits the insufficient class): planning burial through a
  range whose governing data could not be evaluated would contradict the
  guide's Insufficient Information conclusion, so those ranges become
  `insufficient_info` sections rather than candidates.
- **[§12.8] Sections whose kind and boundaries are unchanged carry over their
  state/conclusion/confidence/notes across regeneration** instead of resetting
  to blank — wiping the engineer's assessment of untouched sections on every
  event nudge would make the conclusion workflow unusable; genuinely new or
  moved sections still default to `candidate` / blank.
- **[§10 Tab 4] The rule editor derives `action` from the criterion class**
  (Non-Deviable/Project → exclude, Screening → risk) rather than exposing a
  separate action picker — one decision instead of two that can contradict;
  `allow`-action rules imported from an Assessment keep their engineer's-
  exception semantics through editing.
- **[§10 Tab 2/5] Map-pick for scope KPs and event placement shipped after
  v1** as a one-shot snap-to-route map tool (`kp_pick_tool.py`): *Pick…*
  buttons fill the scope and add-event KP spinboxes, and a profile
  double-click primes the add-event KP — filling the entry surfaces rather
  than mutating the plan directly keeps the existing validation and reason
  prompts as the single write path.
- **[§11.5] Cross-slope shipped as a display series first, not a criterion**:
  the slope panel shows longitudinal, cross and absolute slope from the
  persisted plan profile, with cross slope a two-point difference across a
  configurable ± offset (default auto = analysis step; set it to the
  vehicle's half track width). Signs follow the plugin convention —
  longitudinal +ve = up-slope, cross +ve = deeper to starboard of the
  direction of installation (direction −1 flips it). A cross-slope
  *exclusion rule* remains future work: the display series lets engineers
  see the data before criteria are formalised, and nothing in the schema
  blocks the rule later.
- **[§14.5 / §12.9] Generation writes are atomic per table, not across
  tables**: the store follows the Workbench/Planner whole-layer-rewrite
  pattern which has no cross-table transaction; all generation writes happen
  together in the completion callback and any failure is surfaced, but a
  mid-sequence crash could need the change log/rollback to reconcile. True
  SQLite transactions would be a new persistence pattern for the plugin.
- **[§13] The reason prompt on manual event edits doubles as the confirm**:
  Cancel aborts the edit, OK with empty text proceeds without a reason —
  fewer dialogs than a separate confirm + optional-reason pair.
- **[§14.1] The task's depth sampler is a dedicated `DepthSnapshot`**
  (cloned raster providers + pre-transformed contour features) rather than
  `DepthService`, exactly because DepthService touches live layers; the spec
  mandates the clone pattern, this just names where it lives. `DepthService`
  is still used for main-thread work (profile pane, event depth stamping).
- **[§16] An extra pure test module `tests/test_burial_io.py`** holds the CSV
  round-trip, change-log inversion and the no-new-dependencies import scan
  (the spec folds the scan into the list without naming a home).

## Notable interpretations (spec silent or open)

- **Insufficient Information sections can be dismissed, never silently
  swallowed**: an II range has no boundary events (it comes from no-data
  intervals in the resolution context), so deleting or merging one is not
  event surgery but a *dismissal* of its no-data range. Deleting an II
  section reclassifies the range as a skip (tagged
  `insufficient_dismissed` in `reason_json`, coalescing with adjacent
  skips); merging works only when the II rows are explicitly selected
  alongside a single neighbouring kind — an unselected II between merge
  targets still blocks the merge, and a burial boundary event that must
  extend across an edge II range is moved to the span edge, never removed
  (removal would leave a dangling pair). The dismissal persists in the
  plan's `params_json` (`dismissed_insufficient`) and in the active
  generation's stored context, so a reopened plan and a normal Generate
  keep the range a skip — but never a burial candidate, because there is
  still no data there — while *Generate (fresh)* drops dismissals along
  with all other curation. One undoable change-log entry carries the
  plan, generation, event and section rows together.

- **II resolution has a target kind, but never a new section kind**:
  resolving an II range as *burial* stores the same `params_json` entry
  with a `"burial"` third element (legacy two-element entries stay skip;
  overlapping re-resolutions paint latest-wins), rejoins the range to the
  candidates on Generate (exclusions still win over it), and tags the
  resulting burial section `insufficient_override` in `reason_json` —
  the plan vocabulary stays strictly burial/skip/II, so no renderer,
  editor, CSV or migration surface changes, older plugin versions degrade
  a burial entry to a skip dismissal instead of erroring, and the data
  gap stays permanently visible on a section the engineer chose to bury.
  The interactive edit is boundary-event surgery
  (`events.resolve_insufficient_events`): the union of burial ranges with
  the selected II ranges determines the target coverage, seam events
  inside a merged component are removed (locked aborts), missing edge
  events are created as manual candidates (superseded in place by the
  next Generate's identical boundaries). Merging II rows into a burial
  neighbour records a burial resolution for the same reason — recording
  it as a skip dismissal made the next Generate silently revert the
  merge. Bulk resolution (the length-threshold dialog) reuses the same
  single-entry write path, so any number of slivers resolve as one
  undoable edit; the threshold is user-entered (no shipped engineering
  value).

- **The Data coverage check is a rule kind (`data_coverage`), not a new
  subsystem**: it rides the rule stack's acquisition, caching, enable
  toggle, scope ranges and fire bars, but contributes only *no-data*
  (footprint always empty), so it can never exclude and needs no engine
  changes — resolve simply unions its complement into the II class.
  Sources: the configured bathymetry's no-sample stations (so bathy gaps
  surface as II even in a plan with no depth/slope criterion), or a
  registered polygon input via the existing `polygon_class_intervals`
  with no class filter (optional expression). Its fire bar shows the
  missing ranges (II grey) — what the rule asserts — and the risk
  profile was rejected as a home because hazards never change the
  section partition. The kind is Burial-Planner-only; older plugin
  versions skip it with the standard unknown-kind per-rule warning.

- **Rollback mechanics**: every change-log entry stores the affected rows per
  table in `before_json`/`after_json`; rollback inverts entries newest-first
  (delete rows added, restore rows before). Simple, exact, and testable
  without replaying actions. Entries originally snapshotted the *complete*
  tables; they now store only the added/removed/modified rows
  (`change_log.delta_tables`) — inversion is per-row keyed, so rollback
  behaviour is unchanged while entries stay O(edit) instead of O(plan). New
  entries are appended through the provider (whole-table rewrite kept as
  fallback) with the next seq cached per plan.
- **Sample once, plan fast**: bathymetry sampling moved from
  every-refresh to one persisted pass per plan (`bp_profile`, schema v3).
  The stored samples carry the fingerprints (route, bathymetry inputs),
  scope and cross offset they were built with; any mismatch marks them
  *stale* — shown, never silently rebuilt — and only *Resample profile*
  (or the automatic first build for a never-sampled plan) reruns sampling.
  The threshold-rule analysis consumes the stored series when current, so
  Generate stops resampling too; the 0.1 m boundary-refinement predicate
  still samples live rasters (bounded evaluations, exact boundaries). An
  empty sampling result never replaces stored samples. Derived data — not
  change-logged, copied on plan duplicate. The station step follows the
  data: Auto = the smallest configured bathymetry raster cell (5 m for
  contour-only sources), manually overridable, clamped between 2 m and the
  analysis step with a ~500k-station ceiling — dense sampling of long
  routes was made viable by the RouteFrame chainage index, which replaced
  the per-call full-route walk in ``point_at_kp`` with a one-off index +
  bisection (bit-identical results, asserted in tests).
- **Report export is one self-contained HTML file** (`report.py`, pure
  python): inline CSS and a base64-embedded profile snapshot, so the report
  survives email/archive without sidecar files, prints acceptably from the
  browser, and needs no PDF dependency (the no-new-dependencies gate).
  Content is formatting-only over registry rows — nothing is recomputed, so
  the report cannot disagree with the tool state it was exported from.
- **Conflict clearing**: a `conflict` event whose KP is no longer inside an
  Exclusion Area after regeneration is reset to `candidate` (with a warning),
  not silently back to `confirmed` — the engineer re-confirms it.
- **Direction-aware signed slope**: acquisition stays direction-ignorant
  (positive slope = shoaling/up-slope with KP); the task swaps down/up-slope
  limits when direction is B→A, and the cache key includes direction only for
  signed-slope rules ("direction where relevant", §14.4). This sign
  convention is plugin-wide (see docs/KP_AND_BATHYMETRY.md): the KP
  Mouse profile, Depth Profile default and KP Range Depth + Slope Summary
  all report +ve = up-slope, datum-normalised; side slope +ve = deeper to
  starboard (vehicle leans to starboard).
- **Slope window is distance-based, not station-index based**: the coarse
  slope series differences depths interpolated at kp ± the analysis step, so
  injected stations (route vertices, contour crossings) no longer shrink the
  window and the coarse series measures slope at the same scale as the 1 m
  refinement predicate (which brackets boundaries assuming they agree).
- **Slope rules can evaluate over the vehicle footprint** (`slope_window_m`):
  a slope rule may set the evaluation length to the plough/trencher bearing
  length, so the rule sees the gradient the machine spans rather than
  fine-scale terrain shorter than the vehicle; unset falls back to
  2 × analysis step. The window is part of the rule config, so the
  acquisition cache invalidates when it changes and the refinement predicate
  uses the same window.
- **Burial local slope follows the persisted profile, not coarse rule-search
  spacing**: Auto slope rules and the profile panel difference depths at
  ± one stored profile step. The profile normally follows raster cell size and
  is capped at roughly 500,000 stations, so short steep faces remain visible
  without making thousands of kilometres of route unbounded. An explicit
  `slope_window_m` remains the opt-in vehicle-footprint average. Derived signed
  slope arrays are cached per window within an analysis run and the profile
  step participates in acquisition cache keys.
- **Burial Auto cross offset also follows profile resolution**: Auto samples
  port/starboard at ± one bounded profile step for a local cross-terrain
  angle. An entered cross offset means the burial vehicle's half track width
  and deliberately reports the two-point slope under that physical span.
- **Workflow settings follow the stage that consumes them**: Inputs selects
  route, scope and source layers; the next Bathymetry Profile tab owns profile
  step, cross offset, status and explicit rebuilding; Exclusions owns coarse
  spatial-search spacing, classification sliver cleanup and boundary
  refinement; Plan Builder owns minimum candidate-section length. A missing or
  stale stored profile blocks depth/slope exclusions and directs the user back
  to the preparation stage instead of sampling silently with unreviewed
  defaults.
- **Influence zones and `extend_m` do not invalidate the acquisition cache**
  — they are resolution-time interval ops (§14.4's "reorder/toggle re-runs
  only resolution" extended to the zone parameters).
- **Rule-set JSON format**: `{"format": "subsea_cable_tools.burial.rule_set",
  "version": 1, "rules": [...bp_rule rows sans plan_id...]}` — the
  organisation-owned parameter-set vehicle (§ hard constraints).
- **WD bands edit in a grid** (min WD / max WD / limit, plus down/up-slope
  limit columns shown only for signed slope); blank cells leave that side
  open, blank rows are dropped, and the stored `bands` JSON structure is
  unchanged so existing rules and the engine are untouched. First matching
  band still wins — row order is the precedence.
- **Duplicate plan does not copy generations or the change log** — they
  describe the original's history; the copy starts a fresh audit trail with
  `supersedes_id` lineage.
- **Insufficient-information sections auto-assign the Insufficient
  Information conclusion** (the one conclusion §5 allows to be trivially
  derived); everything else stays user-assigned.
- **Fallback (non-Workbench) routes** are fingerprinted by normalised source
  path only, so stale detection is weaker there — the Inputs tab notes that
  Workbench registration is recommended.
- **Exclusion Area extension is per-side and direction-aware** (before =
  approach, after = departure, like the Constraint Influence Zone); a
  water-depth-multiple extension evaluates the depth **at the footprint
  boundary being extended** (not a scan of the extended range) — simple,
  deterministic, and matches the "1 ×WD stand-off" convention. With no depth
  available at a boundary that side is left unextended with a visible
  warning, never silently guessed. Extension keys stay resolution-time
  (cache-exempt); legacy symmetric `extend_m` is honoured on read and
  rewritten to the new keys on the next edit.
- **Polygon route-corridor buffers are acquisition config** (they change
  where the condition is true), so they participate in the rule cache key —
  and a ×WD corridor appends the bathymetry fingerprint so depth changes
  invalidate it. Stations with no depth under a ×WD corridor degrade to the
  centreline test rather than failing the rule.
- **The per-rule "Excluded sections" bars show the resolved footprint**
  (extension included, via the engine's rule-hit clipping) so the tab shows
  exactly what resolution excludes; raw acquisition remains visible by
  setting the extension to zero.
- **Water depth and slope are separate dialogs over one stored kind**
  (`threshold_profile` + `config.profile` picks the variant) — the schema,
  engine and rule-set JSON are unchanged, so rules keep copying losslessly
  to/from Workbench assessments while each dialog shows only its own fields.
  WD bands live only on the slope dialog: their real use is depth-dependent
  tool slope capability, and banding a depth criterion by depth is circular
  (legacy depth rules with bands keep them silently — unmanaged config keys
  pass through edits).
- **Slope components**: longitudinal keeps signed limits and the evaluation
  length; cross is the two-point difference across the profile's sampled
  ± cross offset, compared as a magnitude (leaning to port or starboard both
  count, so direction of installation cannot change the verdict); absolute
  matches the profile pane's trace including its |longitudinal| fallback
  where cross samples are missing. Cross/absolute boundaries come from
  linear interpolation of the profile-resolution series rather than 1 m
  bisection — bathymetry does not exist off the sampled lines, so re-probing
  would fabricate precision. A slope "search corridor" is deliberately not
  offered for the same reason: terrain is only known along the route and at
  the ± cross offset. The cross offset participates in the rule cache
  fingerprint.
- **Fresh regeneration is explicit, itemised and rollback-able**: normal
  Generate keeps user work by contract; *Regenerate fresh…* confirms with
  exact counts of what will be discarded, keeps client burial-proposal
  events as external reference unless also ticked, and relies on
  ``apply_generation``'s before-snapshot so the change log can restore the
  pre-fresh state — destructive in effect, never in history.
- **`skip_handling` is manual-first with an explicit auto-assign** (TBC /
  Recover to deck / Mid-water transit, plough vocabulary). *Auto-assign skip
  handling…* applies a length policy — mid-water transit up to a threshold,
  recover-to-deck above — but the threshold is user-entered (remembered per
  machine, recorded in the change log), honouring the no-shipped-engineering-
  values rule; existing assignments are never replaced unless overwrite is
  ticked, and the whole assignment is one undoable edit.

- **The map follows the plan selector**: every plan keeps its own
  sections/events/hazards layers, and switching plans checks the selected
  plan's layer-tree nodes while unchecking every other plan's burial layers
  — never removing them, so nothing is lost by switching back and a
  deliberate two-plan comparison can still be re-checked by hand (until the
  next switch re-asserts the selector). Renaming a plan (or changing its
  revision label) retires the old-named project layers and rewrites under
  the new names in the same edit, because the layer names embed both.
- **Background results carry a plan token**: the exclusion analysis and the
  risk scan both record the plan they were started on and their results are
  discarded with a status message when a different plan (or plan file) is
  open at completion — switching plans mid-run must never write one plan's
  results into another. The profile sampler already had this via its
  generation token.
- **The Burial Planner opens as a floating window by default**: the dock is
  sized for a second monitor, and the docked-panel width only suits
  screen-share layouts; re-docking it and closing makes the next open
  docked again (the user's last mode wins), and floating geometry restores
  across sessions.

## Burial Tools registry (schema v6)

- **`bp_tool` is project-scoped and outside the plan change log**: tools are
  shared registry data (the Planner-vessels model) — deleting a plan never
  touches a tool, deleting a tool never edits a plan (dangling references
  render "(unregistered tool)"), and tool edits are not entries in any
  plan's change log; the row carries `source_ref` + `modified_utc` for
  traceability instead. `TABLE_KEYS` includes `bp_tool` for the store's
  generic upsert only — plan rollbacks can never mutate the registry.
- **Configurations are a JSON list on the tool row (`configs_json`), not a
  child table**: configs are always edited with their tool and are small;
  each carries a stable `config_id` so per-section assignments survive
  relabelling. A separate table would add store/rollback plumbing for no
  gain.
- **Per-section tool assignment is curation metadata first**: blank =
  inherit the plan default (`params_json.tool_id`/`tool_config_id`);
  assigning a tool also stamps the reserved `bp_section.method` with the
  tool's type and carries over regeneration. Event labels and kind labels
  still resolve from the **plan** method — switching labels per section
  arrives with mixed-method generation, not before, so a plan never shows
  two vocabularies while generation still evaluates one method.
- **Setting the plan default tool does not mark the plan stale**
  (`update_gen_params(stale=False)`) — it changes presentation and record,
  not generation results.
- **Method-id aliasing is normalised at the boundary and healed at read
  time**: Workbench `"jet"` maps to `"rov_jet"` on rule copy/JSON import,
  and `generation._engine_rule` / `analysis_task.build_work` normalise
  stored `methods_json` too, so rules copied before the fix keep firing.
- **One Trencher method (v7)**: ROV jet and mechanical trenching are not
  distinguished at the planning level, so `rov_jet` folded into `trencher`
  — one alias map (`schema._METHOD_ALIASES`) heals old plans/rules/tools at
  migration and again at read time, and the legacy constant stays defined
  so old exports keep importing. The v5→v6 "all methods of the day" check
  normalises through the same map so chained migrations stay correct.
- **The alter-course risk check is one threshold + one level**: every A/C
  with course change ≥ X° becomes a hazard at the chosen risk level
  (config: `min_course_change_deg` + `default_risk`; no attribute rules).
  The scanner still honours old configs carrying `turn_abs` rules, so
  nothing breaks until such a check is deliberately re-saved through the
  simplified editor. An unassigned level is rejected on OK because
  `scan_route_turns` drops unassessed turns — the check would silently
  record nothing.
- **"All methods" is stored as `[]`, and the v6 migration widens legacy
  lists**: pre-v6 rules were stamped with the full method list of the day
  (`["plough","rov_jet"]`), which adding the trencher method would silently
  narrow — every old rule would stop firing in a trencher plan. The rule
  editor now stamps `[]` (explicit all-methods), and `_migrate_v5_to_v6`
  rewrites any stored list covering the whole pre-v6 set to `[]`.
  A deliberately restricted list (e.g. `["plough"]`) is left alone.
- **Footprints are stored as WKT on the tool row**, normalised to the Import
  Ship Outline body-fixed frame (metres, CRP at origin, front along +Y) —
  a registry JSON travels complete without the source DXF, and the outline
  is ready for KP-placed map display (roadmap: live footprint overlay,
  turning-radius tool path).

## Tool footprint display (Phase 3)

- **The footprint is a transient overlay, not a layer**: scale context is a
  glance-level need, so the canvas rubber band follows the profile
  hover/selection and vanishes with the toggle — no layer churn, nothing
  persisted. Chartlet-grade placements go through the *Place Outline Along
  Route (KP)* Processing algorithm instead.
- **Placement is per-KP UTM with a projected-grid heading**: each placement
  transforms into the local UTM zone (the Dynamic Buffer working-CRS
  pattern) so the outline stays metre-true, and the heading is measured
  between two projected route points ±20 m around the KP — grid
  convergence is handled implicitly rather than corrected explicitly. The
  rotation/heading maths live in pure ``burial/geometry2d.py`` and are
  headless-tested.
- **The KP basis remains the RPL**: the footprint is advisory display; no
  analysis is re-based on where the vehicle body sits (the tool-path /
  turning-radius roadmap will flag deviation rather than re-base KP).
- **The placement algorithm is ellipsoidal-only**: it consumes KPs rather
  than emitting them, so it follows the Burial Planner's WGS84 +
  project-ellipsoid convention instead of exposing the Distance-mode
  parameter of the KP-emitting algorithms.

## Cross-check against the acceptance walkthrough (§16)

Automated coverage: events/alternation/locking (test_burial_events), the
full §12 pipeline incl. screening, influence flags, min-length, no-data,
determinism, proposal diff (test_burial_generation), store round-trip /
duplicate / rollback / migrate-backup (test_burial_store), scoped sampling,
signed+banded thresholds, buffer_field, cancellation, direction mapping and
an end-to-end build_work → task.run → generate run with a warm-cache re-run
(test_burial_task), CSV round-trip + import scan (test_burial_io), the
tools registry / trencher vocabulary / method aliasing / JSON round trip
(test_burial_tools), and the shared-engine extensions with the original
Assessment behaviour untouched (test_rules_engine / test_rules_inputs). The interactive walkthrough steps
(dock UX, profile drag, map sync) need a manual pass in QGIS.

- **Large-plan UI scaling: paint, don't instantiate.** The Plan Builder
  sections table and the profile pane are the two surfaces whose cost grew
  with section count, and both used one Qt object per thing (a `QComboBox`
  per drop-down cell, a `LinearRegionItem` per overlay range / section).
  Both now paint from plain data — `ComboColumnDelegate` draws the current
  label + arrow and creates a single editor on click; `RangeBandItem` holds
  the ranges of one kind as tuples and paints the visible ones — so a plan
  with thousands of Insufficient Information slivers costs the same widgets
  as a plan with ten sections. The per-region tooltips moved into the
  crosshair readout (`overlay_labels_at`) rather than being dropped. Whole-
  table `save_sections` on every edit remains the store's documented
  pattern; the UI side no longer amplifies it.
- **Stall watchdog is on whenever the dock is open, off otherwise.**
  `faulthandler.dump_traceback_later` re-armed by a GUI-thread `QTimer`
  (stdlib, C-level, survives deadlocks). It is process-global, so the dock
  cancels it on close and never sets `exit=True`; the cost is one cancel +
  re-arm every 2 s. Threshold 8 s: long enough that a legitimate synchronous
  write never dumps, short enough that a "not responding" is captured well
  before the user reaches for Task Manager.
- **Reverse KP in the Plan Builder is route length − KP** (the KP Mouse /
  Depth Profile convention), independent of the plan's installation
  direction — direction already governs section reference ordering and
  event semantics, and a second direction-dependent KP would invite
  confusion between the two.
- **Data Explorer management edits never touch the project layer.** A
  project layer carries the user's provider filter (`subsetString`), so any
  scan over it silently skips hidden rows — with the active-rows map filter
  on, "set status" and "remove rows" reported success while changing
  nothing. Every Manage-tab edit therefore opens a *private* layer on the
  same GeoPackage table inside a `QgsTask` (`explorer/manage_task.py`, the
  same pattern the processing algorithms use), runs the shared op from
  `cable_lay_manage_ops` with the task as progress/cancel feedback, and the
  project layer is reloaded on the main thread afterwards. Provider-level
  writes also bypass an open edit buffer, so a layer in edit mode is refused
  rather than edited behind the session's back. Tests drive the same code
  path synchronously (`ManagePanel.run_async = False`).
- **Curation is surfaced through an in-memory "Active rows only" view, not
  the provider filter.** `record_status` is only useful if the table, plots,
  QC and Inspection panels honour it, and a provider `subsetString` is the
  wrong tool for that: it reloads the layer, hides standby rows from the
  Manage tab itself (so a gap fill cannot be reviewed or reversed while it
  is on), and clobbers whatever filter the user had. The Explorer instead
  serves each panel a `LayDataset.active_view()` — a numpy mask over the
  already-loaded arrays, cached per layer, free at any size — while the
  Manage tab always receives the full dataset. The map filter remains an
  explicit, separate option that now restores the previous filter on
  uncheck, and the Sources summary states when a map filter is limiting
  its counts.
- **The Explorer's Project tab owns one data file per QGIS project; the
  Manage tab owns what goes into it.** The file path lives in the project's
  custom properties (the Burial Planner / Planner / Workbench pattern) and
  is *discovered*, never created: saved path, then the same basename beside
  the project (copied project folders), then the file behind the loaded
  cable-lay layers, then the conventional `<project>_cable_lay.gpkg`; a
  recovery is announced once in the status line, a missing file is shown as
  such with *Open…* / *New…* offered. Existing files are never overwritten
  (New / Duplicate refuse) and Delete removes the project layers and closes
  cached sqlite handles before unlinking, because Windows will not delete an
  open file. Import stays in the Processing algorithms: the Manage > Import
  sub-tab opens the matching tool via `processing.execAlgorithmDialog` with
  `TARGET_LAYER` pre-set, so there is one import implementation, one help
  text and one fast-append path, and a scripted import and a UI import
  behave identically.
- **Data-file layers resolve by type suffix, not by expected name.** A
  duplicated `ProjectX.gpkg` becomes `ProjectY.gpkg` still holding
  `ProjectX_cable_lay`; renaming tables in place (gpkg_contents, geometry
  columns, rtree triggers) is not safe across the GDAL versions QGIS 3.30
  and 4 ship. `cable_lay_gpkg_ops.find_layer_for_type` therefore prefers
  `<stem>_<type>`, then bare `<type>`, then any `*_<type>`; "add missing
  layers" only creates a type with no table at all, and the inventory shows
  a differing name or a second table of the same type as a status rather
  than an error. Project layers are matched by decoded provider URI, so
  layer-tree renames are irrelevant.
- **Inventory scans are sqlite-only and run in a QgsTask.** Row counts on a
  multi-GB file cost a `COUNT(*)` per table; reading through
  `QgsVectorLayer` would both freeze the GUI and be unsafe off the main
  thread. `inventory()` opens the file read-only with the standard library
  and reports progress/cancel through the task; the panel disables actions
  and says "Scanning…" until it returns, and every file job (create,
  duplicate, add layers, VACUUM) goes through the same `TaskRunner` with a
  cancellable progress dialog so the user always sees what is happening.
- **Merge is "one span, one outcome"; the target is explicit, never
  inferred from a mixed selection.** Sections are derived from the
  alternating event sequence, so every merge is boundary-event surgery:
  remove what is strictly inside the span, then make each edge carry
  exactly the event the alternation needs given its neighbour (burial
  target: PLDN/PLUP unless the neighbour is burial; skip target: none
  unless the neighbour is burial). `events.merge_span_events` implements
  that rule once for mixed selections, single-row reclassification and II
  absorption; the older same-kind `merge_section_events` is kept as-is so
  existing habits and change-log semantics do not shift. Surplus edge
  events are *moved* rather than deleted-and-recreated when their type
  matches a needed edge, so confirmations and notes survive a merge.

## Ground Model tab and KP re-referencing (not in the v0.3 spec)

- **Units are KP × depth polygons, not a 1-D class strip**: a ground
  model row is `start_kp, end_kp, top_m, base_m` (+ optional `top_end_m`
  / `base_end_m` for sloping horizons; NULL base = open unit). The
  existing seabed-soils polygon rule is a binary KP predicate and stays
  as it is; the ground model is a separate `bp_ground_unit` table so the
  depth dimension exists for the burial-tool questions (what is at the
  target burial depth, not just at the seabed) and for a future
  sub-bottom / geotechnical overlay in the same plane.
- **Soil classes are project-scoped, units are plan-scoped**: the
  vocabulary (`bp_ground_class`: code, label, group, colour) is shared
  across plans like tools and vessels and is not change-logged; the units
  are per plan, change-logged as one entry per Apply/import/re-reference
  (whole-set replacement, rollback restores the set) and copied on plan
  duplicate. Unknown codes met on import are created with a keyword-
  guessed group and a group colour rather than rejected.
- **The ground model does not feed generation** and so never marks the
  plan stale; its plan-level provenance (source document, source RPL,
  the KP map) lives under `params_json["ground_model"]` via
  `update_gen_params(..., stale=False)` — no new plan columns.
- **KP re-referencing is a persisted, monotone piecewise-linear map**
  (`kp_rereference.KpMap`), never a per-point nearest snap. Geometry
  anchors come from walking the *source* revision and projecting onto
  the *target*; stations beyond the offset tolerance or projecting
  backwards are dropped and recorded as gaps that the map interpolates
  across with a `gap` flag. Small anchor sets (hand-entered pairs) use
  an O(n²) longest-monotone-subsequence that breaks ties by offset
  smoothness so the outlier pair is the one dropped; dense samples use
  the O(n log n) form and are Douglas–Peucker-thinned on the offset
  curve. Beyond the last anchor the last offset is carried (unit slope)
  and flagged `extrapolated`; ranges whose mapped length changes by more
  than 10 % are flagged `stretched`, collapsed/turned ones `reversed`.
- **Provenance beats precision**: every mapped unit keeps the KPs and
  revision it was delivered against (`src_start_kp`, `src_end_kp`,
  `src_rpl`); a later re-reference maps from those, not from the
  already-mapped values, so successive RPL changes do not compound.
- **Not done yet (deliberately)**: re-referencing plan events/sections
  themselves when the RPL changes (today they keep their KP numbers and
  go stale), a BAS tab, and SBP / CPT / core overlays — see the README
  notes and the session write-up; the KP map and the depth-plane plot
  are the building blocks those need.
- **The BAS register stores conclusions, not a burial-assessment method**:
  consultancies differ (BPI, CBRA, bespoke) and clients rely on the
  consultant's numbers, so the tab is a KP-range register with a
  per-plan flexible column set (`values_json` + `params_json["bas"]
  ["columns"]`) rather than a calculation. Only start/end KP are real
  columns so the store schema never changes when a study adds a field;
  renaming a column keeps its key (no data loss), removing one drops the
  values on the next Apply. Rules that consume BAS columns (required DoL
  vs tool capability, residual-risk bands) are the intended next step
  and can read the register by column key.
- **Spreadsheet behaviour lives in one widget** (`spreadsheet_table.py`):
  copy/paste/fill/clear/undo are table-level and reach the owner through
  ordinary `itemChanged` signals, so the BAS tab keeps a single data path
  and the widget can back other editable tables later. Cell-edit undo is
  in-table (unsaved edits); saved state is undone through the change log
  as everywhere else.
- **Overlays are offset ribbons, not competing line styles**: the ground
  model (seabed class, class at target depth) draws to port of the route
  and the BAS register to starboard, both as ordinary per-plan gpkg
  layers in the plan's group that ride the existing parts-based refresh
  (`ALL_PLAN_LAYER_PARTS` gains "ground"/"bas"), naming, rename/remove/
  restore/switch and stale-field healing. Sections stay on the line and
  the tool path keeps its own geometry, so nothing overdraws. Colours are
  feature attributes with a data-defined stroke so the renderer is built
  once; the BAS layer's fields are derived from the plan's column list
  (the only per-plan schema in the tool), which the stale-field healer
  already handles. Overlays are clipped to scope and route and skip
  off-route rows instead of raising.

- **One condition vocabulary for attributes** (`attribute_rules.py`): risk
  checks and the polygon-class exclusion both store conditions as the same
  small dicts — `{"match": v}`, `{"min", "max", "min_inclusive",
  "max_inclusive"}`, `{"expression": text}` — so one pure module owns
  matching, validation and the readable summary, and one widget
  (`tabs/attribute_widgets.AttributeRulesTable`) edits both. The inclusive
  flags default to *true* when absent because that is what the pre-flag
  `a-b` text form meant; the editor writes them explicitly (new ranges
  default to `[a, b)`) so adjoining bins never double-count a boundary.
  Expression rules are evaluated where the `QgsFeature` is (the main-thread
  snapshot / the engine's matcher) and reach the pure evaluator as a list of
  pre-computed hits, keeping `risk.py` QGIS-free and the worker thread away
  from layers. Older plugin versions read a range rule as inclusive and an
  expression rule as never firing; the polygon rule's `match_values` stays
  the simple path and `match_rules` / `match_expression` are additive, so
  no schema bump and no migration.

## Persisted analysis, profile identity, KP-range targets (schema v10)

- **The latest Exclusions recompute and Risk scans live in `bp_analysis`
  (one row per plan), not in `bp_generation` or `params_json`.** They are
  derived display state: writing them into the plan would change-log every
  recompute and bump the plan's modified time; writing a generation row
  would make a recompute look like a Generate. Not change-logged, not
  copied by Duplicate (like generations), deleted with the plan.
- **Display vs derivation.** `PlanModel.context` stays the resolution the
  plan was generated from (section derivation on manual edits);
  `display_context()` is the latest recompute when stored. Before this, a
  recompute overwrote `context` in memory only, so edits derived sections
  from a different stack until the plan was reopened.
- **Currency is fingerprinted per criterion / per check** (kind, action,
  class, methods, config, the registered input it reads and — for depth /
  slope criteria — the stored profile's sample time) plus a named global
  part (scope, direction, method, sample step, sliver, refinement, route
  geometry). Names, notes and order are excluded so renaming never flags a
  result. Feature edits inside an input layer are *not* detected (hashing
  every input on each refresh is too slow); tooltips say to Recompute after
  editing inputs. Plans generated before v10 are judged against the
  generation's own frozen rule stack and parameters.
- **Profile identity is content-based.** Route = hash of the RouteFrame's
  WGS84 geometry at 7 dp. Bathymetry = per layer (normalised source +
  `gpkg_contents.last_change` for GeoPackage tables / newest of .shp+.dbf
  / file mtime, feature count, depth conventions), keyed by source not
  layer id so a re-added layer matches. The v1 fingerprint is kept only to
  recognise profiles sampled before v2 (no mass "stale" on upgrade).
  Installation-path results that depend on bathymetry reuse the same
  fingerprint and are likewise also judged by the v1 formula, so they do
  not flip to stale on upgrade.
- **Bathymetry layers are relinked by source in memory** when their saved id
  is gone; the Inputs tab offers to save the relink rather than rewriting
  the plan silently on load.
- **Target burial depth by KP range is stored in `params_json`**
  (`target_burial_ranges`) beside the existing `target_burial_m` default —
  no schema change. Ranges may not overlap (a KP has one target). The
  target stays informational for generation: exclusions decide where to
  bury; the target describes how deep, feeding the ground model, Plan
  Builder column, CSV and report. The reserved per-section
  `target_burial_m` column is left untouched for a future per-section
  override.
- **Hiding Insufficient Information on the profile is display-only.** The
  per-criterion no-data (`rule_nodata`) is recorded so the profile can say
  *which* criterion lacked data and filter by it; changing what the plan
  treats as Insufficient Information remains a Plan Builder decision
  (resolve as skip/burial), keeping the audit trail in the change log.

## Multi-tool plans (no schema change)

- **Labels follow each section's tool, not the plan**: this supersedes the
  v6 note that labels resolve from the plan method. A burial section's
  `method` (its tool's type) picks its event labels, section code and kind
  label; sections without a tool use the plan default tool's type
  (`tools.plan_label_method`), then the stored plan method, then plough.
  Plans with no per-section tools therefore look exactly as before.
- **Vocabulary kept deliberately small**: ploughs PLDN/PLUP (PS); every
  post-lay burial tool — Trencher/ROV and MFE — Start PLB/End PLB (PB);
  Inspection Start/End Inspection (IN). Skips and Insufficient Information
  are tool-neutral. Stored event types stay generic
  (`BURIAL_START`/`BURIAL_END`), so no event rewrite or migration is needed;
  `tool_type` and `bp_section.method` were already free text.
- **Tool transitions are single points**: continuous burial that changes
  tool is an END and a START at the same KP. `events.travel_key` sorts END
  before START at equal KP so alternation stays valid and the zero-length
  skip between them is dropped by `build_sections`. A transition moves as
  one boundary (the partner event follows) and may not cross another
  boundary. Planned overlaps/handover lengths are a later refinement.
- **New plans no longer ask for a method**: the stored method is only the
  fallback vocabulary (plough). New exclusion rules are stamped `"[]"` (all
  tools); existing plans' rule filtering is unchanged. Generate still
  evaluates one method per run — automatic tool choice is future work.
- **Merging across a transition keeps the first section's tool** (travel
  order); moving a boundary re-applies tools by position, because
  overlap carry-over cannot choose between two parents.
- **Installation Paths use the plan default tool configuration.** Whole-route
  generation asks for confirmation on mixed-method plans. With planned plough
  sections enabled, each paired PLDN and PLUP defines a separate solve in
  installation order. A constrained approach can start farther back in the
  same run. An infeasible run leaves the previous saved result available.
  Tow tracks cover the periods when the plough is down. Older plugin versions
  can edit the plan and generate whole-route paths. Use the updated plugin
  to regenerate section-aware paths.

## Proposed post-lay operations with repeat or reverse passes

The existing plan describes one installation pass. Its event pairing, locks,
skip handling, section references and coverage totals rely on a single travel
direction and non-overlapping sections. Keep that representation for existing files.

For a future inspection or jet-trenching workflow, give each operation pass
a stable ID, sequence, activity, route revision, direction and tool/configuration.
Store travel-from and travel-to KPs with the pass. Use their low and high KPs
for spatial lookup. A skip belongs to a particular pass. Two passes may cover
the same KP, including in opposite directions. Take the union of covered
ranges for unique route coverage and sum pass lengths for tool travel or effort.
Profiles, notes, exports and change records should identify the pass wherever
a KP can have several results. A pass selector will also prevent an edit to one
pass from moving another pass's boundary.

Before adopting that model, round-trip an existing plan as a single pass and
compare its events, section IDs, references, locks, lengths, exports and undo
history. Exercise reverse passes, partial overlaps, repeated passes, skipped
areas treated on a later pass and interrupted/resumed work. This is a design
proposal. The current planner continues to use its single-pass model.

## One KP definition; RPL-referenced plans

- **KP is measured, never read from the RPL.** Every tool measures KP as
  geodesic chainage on **WGS84** (`make_distance_area` no longer follows
  the project ellipsoid). The method statement is docs/KP_METHOD.md.
- **Between vertices the route follows the KP path** (October 2026):
  the geodesic for geodesic KP, the straight grid line for grid KP,
  whatever CRS the line is stored in (`kp_geo_utils.path_points`). Where
  the path departs from the stored segment by more than 1 mm at its
  midpoint, `RouteFrame` and `RouteStationing` add a point every 250 m
  along it (sub-segment lengths scaled to the vertex-to-vertex length, so
  vertex KPs are exact); positions, nearest points and slices follow it and
  point -> KP -> point round-trips. This replaces "linear along the stored
  segment" (`follow_stored_geometry`, now ignored), which on a route in
  latitude/longitude ran straight in degrees: 14 m off the geodesic mid-way
  along a 20 km leg at 57.5 N, 350 m along 100 km, up to 1.8 km on 300 km
  deep-water legs (KP of a point on the geodesic up to 500 m out). The
  Burial Planner chose the stored line so plan geometry overlaid the RPL in
  a map drawn in degrees; plan sections now sit where their KPs are, which
  a projected map draws within 1 m. Only display playback keeps the drawn
  line: `RouteFrame(path=PATH_DRAWN)` (Lay Planner transit). Two Depth
  Profile goldens on a high-latitude degree route were regenerated.
- **Routes are assembled one way**: `kp_geo_utils.ordered_route_geometry`
  (SeqNo order when every feature has one, else layer order; touching legs
  joined; never noded, re-ordered or reversed). The union/`mergeLines`
  builders in KP Range CSV / Highlighter / Place KP Points (x3) / Chartlets
  / A/C points / Seabed Length / KP Plotter / Depth Profile could re-order
  or flip legs and give different KPs from the KP Mouse Tool.
- **The only thing taken from an RPL is its start KP** (stated KP of its
  first position). `RouteFrame(start_kp_km=...)` offsets every KP in and
  out; the Burial Planner builds RPL routes only via
  `rereference_qgis.rpl_route`.
- **Stated KPs are checked, not used** (`kp_datum.check_route_kps`): below
  1 m silent, 1–5 m info, 5 m+ warning on the Inputs tab; a document
  chained on the map projection is recognised by comparing with planar
  (UTM) chainage. Positions never change because of the check.
- **Nearest KP to a map position is the measured nearest point.** On a
  geographic route the perpendicular foot is found with x weighted by the
  ellipsoid's degree of longitude over latitude at each segment,
  cos(phi)(1 - e2 sin2 phi)/(1 - e2) (`kp_geo_utils.metric_x_scale`, also in
  `RouteStationing.measure_along`). In plain degrees the foot slid along the
  leg by ~0.4 x the offset at 50 N and could pick the wrong leg at an alter
  course; with cos(phi) alone (a sphere) by ~0.3 % of the offset. Accuracy:
  under 2 mm 100 m off the route, ~0.1 m 1 km off. Points on the line are
  unchanged.
- **Grid (Cartesian) KP: one grid rule, reported and checked.**
  `kp_range_utils.resolve_kp_grid`: the grid CRS set (KP settings or a
  plan), else the route's own CRS when projected, else the project CRS when
  projected, else the UTM zone at the route start ("chosen automatically").
  Processing's distance-mode parameter and `make_kp_distance_area` used
  different orders (layer vs project CRS first); they now share this one.
  `kp_basis_notes` (RouteFrame / RouteStationing) state the basis, warn
  when vertices lie outside the grid CRS's area of use, and give grid minus
  geodesic KP at the route end. Grid KP is not refused outside the zone
  (some RPLs are chained that way); it is flagged.
- **Routes across +/-180 deg are refused** in RouteFrame and RouteStationing
  (`AntimeridianError`, with the split-and-start-KP workaround). KP was
  right, but positions on the crossing leg ran round the globe (16 000 km
  off) and picks were ~50 km out; the Burial Planner and Workbench rules
  already refused.
- **Workbench RPL edits keep the KPs before the edit.** `rpl_engine.recompute`
  cascades cumulative KPs from the position at the first edited leg; it
  used to re-sum the stored (rounded) leg lengths from the route start, so
  rounding built up along a long RPL and moved KPs the edit never touched.
- **Start KP is stated, and always visible** (October 2026). Most RPLs start
  at KP 0; detecting another start is useful, but the user must see it and
  be able to change it. The KP Mouse Tool, Depth Profile, KP Plotter and
  Span & Slack Analysis show a Start KP box, pre-filled from a Workbench RPL
  lines layer (`kp_datum.lines_layer_start_kp`, by its `rpl_id`) with a note
  when it is not 0; other line layers start at 0. Processing algorithms do
  **not** detect it: a Start KP parameter (default 0, `processing/kp_common`)
  makes the user check it, and the log states it with the KP basis. The RPL
  import summary shows a non-zero start KP and the stated-KP check
  (`kp_datum.check_position_kps`).
- **Workbench positions at a document KP follow the geodesic**
  (`rpl_engine._along_leg`): the fraction of the leg comes from the stated
  KPs, the position from the geodesic between the two positions, so the
  assembly fit and lay-simulation depth sampling sit on the KP path (straight
  in degrees was 14 m off mid-way along 20 km at 57.5 N). Compare revisions
  measures offsets on WGS84 (`compare_panel._geodesic_m`), not the sphere.
- **A leg that cannot be measured is never 0 m.** RouteStationing (Depth
  Profile, Span & Slack Analysis, Lay Assessment) and the Explorer's
  interval listing / as-laid RPL raise with the leg named; they used a
  planar length in CRS units (degrees as metres on a geographic route) or
  0 m, shifting every later KP. RouteFrame keeps ending its index there and
  now reports it in `kp_basis_notes`.
- **Burial results made before the KP path change are flagged, not
  recomputed.** `PlanModel.kp_path_component` is `kp-path:<kind>` only when
  the route's KP path is more than 1 m from the stored line somewhere
  (`RouteFrame.max_path_departure_m`, midpoint check per leg). It joins the
  exclusion global fingerprint (a stored run without it is reported out of
  date, unlike other empty components), the profile identity and the tool
  path fingerprint (only when non-empty), so short-leg routes keep their
  digests and nothing flips on upgrade there. Risk checks carry
  `RISK_KP_METHOD` unconditionally: the nearest-point fix moved hazard KPs
  beside the route on every route, so every earlier scan reads out of date
  once.
- **Datum transformations are reported, not chosen.** `kp_geo_utils.datum_note`
  names the operation QGIS uses from the route's CRS to WGS84 and its
  stated accuracy (warning for a ballpark one); RouteFrame keeps the stored
  CRS (`_origin_crs`) so a route reprojected first is still described. The
  user's project transformation settings stay in charge.
- **Display copies, not altered routes, for latitude/longitude maps.**
  QGIS draws a layer straight in its CRS between vertices; *Densify Route
  Along KP Path* writes a copy with the KP path's points (every 250 m where
  it departs by more than 1 mm), leaving RPL data untouched.
- **KP Mouse hover depth is best effort.** Depth at the cursor and at the
  KP come from the configured sources (`DepthSampler.sample_point_detail`:
  rasters by resolution, then the nearest contour only inside that layer's
  extent). Network rasters are skipped; a sample slower than 150 ms defers
  depth to the mouse stop; an error turns it off for that tool instance.
- **A line layer passed as a feature source is read in route order**
  (`_normalise_geoms` through `ordered_route_features`), so
  `RouteFrame.from_source(layer)` (e.g. the Explorer's off-line check)
  matches every other KP tool.
- **Plans record their KP datum** (`params_json.kp_datum`). A plan stored
  before start-KP support on an RPL that does not start at 0 is renumbered
  once on open (constant shift, one change-log entry, undoable).
- **Moving a plan to another RPL re-references it by seabed position**
  (`plan_rereference.map_plan` through a geometry `KpMap`): scope, targets,
  resolved no-data ranges, path adjustments, events (positions re-stamped),
  sections (mapped, so tools/notes/conclusions stay), hazards, rule ranges,
  ground/BAS rows (delivery `src_*` KPs kept) and the stored analysis
  context — one change-log entry. "Keep KP numbers" remains available.
  A newer Workbench revision of the plan's route is announced.
- **Imports name their KP reference**: the Import plan wizard and the events
  CSV import ask which Workbench RPL the file's KPs refer to (a planner
  export's `# rpl_id` is pre-selected) and translate by seabed position;
  *Register another RPL…* opens the Workbench import. The Workbench is the
  RPL register — no second list per plan.
- **Cartesian (grid) KP is one plugin-wide option, not a per-tool one.**
  `kp_range_utils.make_kp_distance_area` honours the setting
  (`SubseaCableTools/KP/distance_mode`, `grid_crs`); `GridDistanceArea`
  measures planar distances in the grid CRS for geometries in any CRS
  (grid chosen by `resolve_kp_grid`, see above), keeping WGS84 for
  bearings/projections. Only KP-producing
  sites use it; bathymetry sampling, seabed length, transit measure and the
  Workbench RPL editor stay geodesic. Burial plans store their mode in
  `params_json.kp_datum` so the global switch never renumbers a plan;
  switching a plan maps KPs vertex-by-vertex (same geometry) through the
  plan re-reference. Worker copies go through `clone_distance_area` (a plain
  `QgsDistanceArea(copy)` would silently fall back to geodesic).

## KP-range tables and their reference RPL (October 2026)

- A KP-range table (start/end KP fields, geometry optional) is read by the
  Exclusions `kp_range_table` criterion and the Risk Profile `kp_table` check.
  Both configs record `kp_rpl_id`, a readable `kp_rpl_label`, the RPL's start
  KP when referenced (`kp_rpl_start_kp`) and `kp_unit` (km or m). "This
  plan's RPL" is stored as the plan's resolved RPL id, not "", so the table
  stays tied to the revision it was quoted on when the plan moves; "" is
  stored only for a plan route that is not a registered RPL.
- The table's rows are never rewritten. Each read translates them onto the
  plan route: identity on the plan's RPL, otherwise a geometry `KpMap` from
  the reference RPL (`rpl_reference.table_kp_map`). A change in the reference
  RPL's start KP since it was recorded shifts the quoted KPs first. Flagged
  translations (gap, extrapolated, stretched, reversed) are listed by quoted
  KP in the analysis warnings (persisted with the analysis) and scan messages.
- Rows with missing fields or non-numeric KPs are counted and reported, not
  skipped silently. Text with a decimal comma or units is rejected rather
  than guessed ("12,345" is ambiguous).
- Exclusion tables are read on the main thread (small, and translation needs
  the model); the translated ranges' digest joins the cache key, so a changed
  translation re-acquires the rule. A criterion saved before references were
  recorded is read on the plan's RPL with a note, and moving the plan to
  another RPL stamps it with the RPL it was implicitly using.
- Risk rows become hazards over their translated range (clipped to the
  scope), keyed `row:<feature id>` for review carry-over, with the quoted
  range and reference kept in the hazard's attributes. Risk comes from the
  attribute rules or the default; proximity bands do not apply.

## Numeric Ground Model datasets (schema v12, October 2026)

- **A dataset is the unit the user manages**: one variable (e.g. CPT su) for
  many investigations, with its measurements source, its placement layer and
  its colours (`bp_ground_dataset`, project-scoped like soil classes and not
  change-logged). Measurements live in `bp_ground_profile` keyed by
  `dataset_id`, one row per investigation, and are replaced as a set in one
  transaction; removing a dataset deletes them. A plan's
  `params_json["numeric_ground"]` holds only `mode`, `dataset_id` and the depth
  window, so duplicating or rolling back a plan never copies measurements.
  The v11→v12 migration groups earlier imports into one dataset per
  variable/unit, kept rather than dropped so they can be inspected and removed.
- **Placement is read live, never copied**: a KP-range layer (start/end KP
  fields, unit and the RPL they are quoted on, the same keys and translation as
  the Exclusions/Risk KP-range tables via `kp_table` and
  `rpl_reference.table_kp_map`) or a polygon layer crossed by the plan route.
  It is re-read on every refresh and on the layer's edit/commit/rollback
  signals (QGIS 4 does not emit `dataChanged` for edits), so a plan's RPL
  change needs no re-reference step and the earlier per-plan assignment copies
  are gone. The layer is found again by id, then source path, using the
  registered-input keys (`layer_id_hint`, `layer_source`, `layer_name`); registered
  inputs themselves are plan-scoped, so a shared dataset cannot reference one.
- **Measurements are a copy with a fingerprint**: re-reading a large table on
  every refresh would be slow and a moved file would empty the plot. The
  source, header row and column choices *by header name* are stored, with the
  source's mtime/size (file) or `layer_fingerprint` (layer); a change is
  reported and *Reload* re-reads with the same choices, refusing a renamed
  column instead of guessing.
- **One import shape**: ID, depth (or interval top), optional interval base,
  value. Long/wide formats, variable/unit columns and a flags column were
  removed: a second variable from the same file is a second dataset. Nothing
  is mapped from column names; the user chooses every column and the dialog's
  check line reports the parsed result. Ranges, field names and units are
  never suggested by the code.
- **Colour classes** are `attribute_rules` ranges (`min`/`max` with
  `min_inclusive`/`max_inclusive`) plus `colour` and `label`, edited with the
  Exclusions value-range rows (`AttributeRulesTable`). Rows keep their order
  and the first matching row wins; overlaps and uncovered ranges are reported
  in the summary, not rejected. Values no class covers are drawn dark grey,
  distinct from missing (light grey).
- **Trust through checks, not inference**: *Check…* tabulates every
  investigation against its KP ranges and reports unmatched IDs both ways,
  ranges beyond the route, overlaps and scope coverage; *Export cells…* writes
  the plotted KP × depth cells so the plot can be reproduced outside QGIS.

## CPTs from AGS files (schema v13, October 2026)

- **Home: Ground Model ▸ CPTs, project-scoped, not a registered input**:
  CPTs are ground investigation data shared by every plan, like soil classes
  and numeric datasets. Registered inputs are plan-scoped *layers* that
  criteria read, so CPTs are not one. The import still carries the Input Data
  Register details (originator, revision, status, received, quality, notes).
  The generated `bp_cpt_locations` layer is an ordinary layer that can be
  registered for a Risk Profile check.
- **Import straight into the plan GeoPackage, not "load a layer, then
  register"**: AGS files are not QGIS layers, and the positions often live in
  a separate table, so a two-step path would need a manual join first and
  would break when a layer is removed.
  - The tables: `bp_cpt_campaign` (one import: files, choices, fingerprints),
    `bp_cpt` (headers, summary columns) and `bp_cpt_data` (readings JSON,
    loaded on demand), plus the point layer.
  - Positions are stored in WGS84. KP and offset are measured on each plan's
    route whenever shown, never stored, so moving a plan to another RPL needs
    no re-referencing.
  - A changed file is reported and *Reload* re-reads it with the same
    choices, as for numeric datasets.
  - The map layer is rewritten after the registry transaction commits; the
    OGR writer cannot run inside the SQLite transaction (the file is locked).
- **Own AGS reader (no dependency), all three CPT families**: STCN (AGS 3),
  SCPG/SCPT/SCPP (AGS 4.0–4.1) and CPTG/CPTT/CPTP (AGS 4.2, which deprecates
  SCPx).
  - Group and heading names are normalised (no `*`, `**` or `?`).
  - Parsing is line-based, because neither edition allows line breaks inside
    values. A line whose field count is wrong is re-split on its quoted
    commas, which recovers real files with an unescaped quote. AGS 3
    `<CONT>`, heading continuation and continued `<UNITS>` rows are handled.
  - Problems are warnings, not exceptions, except for a file that is not AGS.
- **Units from the file, edition defaults otherwise**: canonical m / MPa (qc,
  qt) / kPa (fs, u). A missing unit takes the edition's default (AGS 3 MN/m²
  and kN/m², AGS 4 MPa) with a warning. An unknown pressure unit drops that
  channel. An unknown depth unit rejects the file.
- **AGS 3 pore pressure position is an explicit, per-import choice**: AGS 3
  does not define STCN_PWP1/2/3 positions. PWP1 is read as u2 (standard
  piezocone) unless the user chooses u1/u3, and the assumption is listed in
  every test's warnings.
- **CPT names are visible choices**: the default rule is the *file name* when
  every file holds one location and the *location ID* otherwise. Generic IDs
  such as `0001` made the location ID useless for joining. Pushes at one
  location gain `#test`; a remaining duplicate gains ` (2)` with a note.
  - Joining to the table is exact first, then optionally ignoring case,
    spaces and punctuation, only when unambiguous and always reported.
- **Table columns are the user's**: as for numeric datasets, nothing is mapped
  from headers unless *Suggest columns from headers* is pressed.
  - The header row starts at the fullest of the first rows, a visible and
    editable starting point.
  - Numbered horizon columns are chosen by their first member; the family is
    found by the header stem.
- **Derived values are computed when shown, never stored**: the readings stay
  as delivered, and the project's CPT settings (bp_meta `cpt_settings`) apply
  everywhere at once.
  - The formulas follow Robertson & Cabal (2022), with Ic iterated to 1e-6 in
    n. Readings are zeroed at the seabed by default; a 4.2 `CPTG_RLOC = S`
    (deck) adds the water column.
  - Su is a band (Nkt 15 and 20, the range AGS 4.2's CPTM example and
    offshore practice use), for fine-grained readings by default. Dr uses
    √(Qtn/350) for coarse-grained readings.
  - Delivered values (qt, Rf, Bq, qnet, u0, SCPP / CPTP interpretation) are
    kept for comparison, never overwritten.
- **Placement without interpolation**: a CPT is used within a maximum offset
  of the route. It represents up to a half range either side of its KP,
  never past halfway to the next CPT, so ranges never overlap and gaps stay
  blank. The settings are per plan, because offsets depend on the route.
- **Fence-diagram traces, not interpolated sections, on the Ground Model
  plot**: one painted item draws every CPT at its KP, with a trace width
  fixed in screen pixels so traces read at any KP zoom, plus an SBTn strip.
  Labels that would overlap are skipped. The colour *section* remains the
  numeric-dataset path.
  - A CPT value can become a numeric dataset: source kind `cpt`, binned to
    depth intervals because CPTs repeat depths. The placement kind is
    `cpt_points`, read live.
  - Su and qc datasets start with BS 5930 strength terms or indicative qc
    density terms as colour classes. This is a deliberate exception to "no
    suggested ranges": they are published standard terms, shown and editable
    before saving.
- **The log window never removes plot items**: under QGIS 3.x's PyQt5,
  removing any pyqtgraph item prints "unable to convert a QVariant back to a
  Python object" (from GraphicsObject.itemChange; returning the value instead
  of calling the base is not safe across the C++ boundary). The window builds
  its tracks, curves, chart and painted strata/SBTn items once and updates
  them with `setData`. Hidden tracks collapse to zero width.
- **Not done yet (deliberately)**:
  - CPT values do not feed Exclusions, BAS or Plan Builder.
  - SBTn zones 1, 8 and 9 (which need the full chart region tests).
  - Dissipation tests (SCDG/SCDT, CPDG/CPDT).
  - Fence sections along arbitrary lines.
  - A CPT section in the HTML report.
  - The soil-class codes in some contractor summaries follow no published
    scheme found; they are kept as text and coloured through the project
    soil classes.

## Span & Slack Analysis window (October 2026)

- **The window follows the project.** The plugin keeps one window across
  openings and projects, so it lists rasters again when layers are added or
  removed, re-reads the Workbench, library and layers on each show, and on
  opening another project switches to that project's scenario file and last
  scenario. Unsaved settings are kept on screen (marked unsaved), never
  written anywhere automatically.
- **Scenarios store each raster's source with its layer id.** A raster
  removed and added again (new id) is relinked by source; one not in the
  project stays in the settings (so the cached seabed still matches) and is
  named in the Seabed status.
- **Antialiased lines, 1 px on the tension, slack and slope rows.** Qt
  strokes antialiased lines wider than 1 px as polygons: on a 40 km rough
  route (80,000 stations) dense curves took a full redraw from 70 to 350 ms.
  Curves are thinned to one min/max pair per pixel and the secondary rows
  drawn at 1 px (Qt's fast antialiased path): 35 ms. The profile keeps its
  thicker seabed and cable lines (smooth, so cheap).
- **A run keeps the zoomed view when its KP range is unchanged** (live
  updates always did; the Run button fitted the whole profile). The *A*
  button and *Fit* fit every row together.
- **Spans the seabed data cannot resolve are indicative, not hidden.** A span
  needs three data intervals (two to show a sag; each support placed only to
  within half an interval). Shorter ones are drawn light blue and listed as
  information, not counted as red or amber; spans at an entered feature or
  body are exact. Stretches where three intervals exceed the reporting length
  are flagged (amber beyond the red length), so coarse data never reads as
  "no spans". The reporting limits are project criteria and are never
  changed to suit the data. Find tension and the sweep still use every
  modelled span.
- **Auto noise filter from the measured variation, capped.** Robust sigma
  from second differences; average `(4 sigma / gap)^2` intervals, at most two
  intervals and half the reporting length. The cap matters: on 25 m data the
  "variation" is relief, and an uncapped two-interval (50 m) mean erased every
  span. Scenarios saved before keep their manual value.
- **Fliers are listed, never removed.** Automatic despiking would also remove
  real boulders a cell or two wide.
- **Indicative spans are a light fill, not a hatch.** Qt 5 scales brush
  patterns with the plot transform until they vanish.
- **Hidden setup rows leave the form layout on Qt 5** (it keeps their spacing;
  Qt 6.4+ uses setRowVisible).
- **The Slack plot shows bottom slack by default** (laid over the seabed: 0
  where the cable lies on it). Over the route (the RPL convention) a lying
  cable sits at the fill, so a span read as positive slack (+0.07% at a
  40 m suspension whose cable is 5.7% shorter than the seabed under it);
  that basis stays as an option. Both are running windows (a length budget,
  not the state at a point: part-way along a span a short window can hold
  more cable than the flat floor under it), so the shortfall is shaded only
  where the cable uses less than the seabed, and each span's shortfall in
  metres (as drawn, no window) is in the Spans table.
- **No finite tension is said, not drawn.** A cable laid shorter than the
  seabed has no finite tension (inextensible); the pull-taut search limit
  (2000 kN) is left out of the tension plot and replaced in findings,
  readouts and exports.
- **Friction is live too.** A friction change sets the friction on the kept
  stations (``with_friction``) and solves again; the highest tension for
  spans within limits is frictionless and is kept. Find tension and the
  sweep say when the stations they ran on have changed since.
- **Events are display only, at the analysis's KPs, never shifted.** RPL
  events use the measured KPs of their positions; Route Comments and the
  Burial Planner plan show only when made on the same RPL (or layer), start
  KP and KP convention, on the route as it is now (comments: route length
  within 1 m; plans: the RPL fingerprint they were generated on), else they
  are left out and counted in the Events tab. An RPL event a modelled body
  or seabed feature carries (within 50 m) is drawn once, as that item; RPL
  repeaters, joints, BUs and equalisers and RPL or burial crossings the
  model does not carry are information findings. Event text no Workbench
  event rule matches is tried against common names (``RPT 12``, ``A/C 3``).
- **Event labels sit in a lane above the profile, laid out in pixels.** One
  painted item per row (lane, leaders, guides), labels on 1-4 rows that
  never overlap (priority: the model, RPL bodies, crossings, comments and
  markers, operations), a tick at every event and hover for the rest; the
  lane is inside the profile's row so each leader runs on down to the cable.
  Ranges are bars, labelled only where a stretch is wide enough.
- **Own markers are Route Comments where the route is on the map** (they
  are seen on the map and by others); scenario markers cover profiles with
  no map route and quick notes, and are kept out of the keys that say the
  results are current. The comment register and the burial file are watched
  by file time: the register's own connection is shared in QGIS, so its
  ``data_version`` misses the Route Comments dock's writes. The burial file
  is read with plain SELECTs, its journal mode left as it is.
- **Cable colour classes are fixed** (quarters of NPTS, kN bands, the loop
  check's limits), never stretched to the data, so a colour keeps its
  meaning as the lay control moves; red and amber stay with the findings.
  No colouring by span severity (already filled), bend radius (the route
  model has no EI) or reaction per metre (a point load over the station
  spacing). Paths are built for the KPs in view, each pixel's highest and
  lowest point kept.

## Tools across project changes (October 2026)

- **Leave on `aboutToBeCleared`, follow on `readProject` /
  `newProjectCreated`.** QGIS emits `aboutToBeCleared` for New, Close and at
  the start of opening a project, while the old layers still exist, and never
  removes a plugin's canvas items or (on Open) its active map tool. Every tool
  drops the old project there: runs, timers, map tools, canvas items,
  file handles, cached routes and panels; pending edits go to the file they
  belong to. Nothing is opened, created, added or written as a project entry
  in that handler or on `cleared`: a read follows, and the unavailable-layers
  dialog can run the event loop in the middle of it. The next project's
  files are resolved once it is ready (or on the next show); after a Close
  the tools stay inert.
- **A project that has not used a tool gets nothing from it until the user
  works in it.** Every unsaved project shares one default file per tool in
  the profile folder, so the Burial Planner, Planner and Workbench list what
  is there but open no plan, scenario or RPL, add no layers and write no
  project entry until the user picks or creates something. Projects that
  already use a tool open as before. Route Comments never reuses a register
  unasked: *New register* suggests a free name and asks before opening an
  existing register (one is never overwritten).

## Shared KP profile pieces (October 2026)

- **`plotkit/` holds what KP profiles share.** Span & Slack's pieces that draw
  correctly under QGIS 3 with display scaling (axes that paint directly,
  filled stretches as single paths, a full-viewport repaint on Qt5, menus
  that stay open while boxes are ticked) moved there unchanged, and Span &
  Slack imports them. `KpRowStack` adds the common shape: a status bar, rows
  on one KP axis in a splitter, crosshair, tooltip, Plots menu, fit and
  reverse KP, with items built once and updated (removing pyqtgraph items is
  slow and noisy under QGIS 3.40). New profiles build on it; moving the
  existing ones is separate work.

## Route Comments review panel and map images (October 2026)

- **Table on top, the comment below it.** The table runs full width; under
  it a header strip (number, location, status and priority saved at once,
  previous / next, follow on the map), then the thread (with a Details tab)
  beside the comment's images. Below about 540 px wide the two stack, and
  they go back side by side above 600 px, so they do not flap. The image
  pane shrinks while the comment has no image and gets the user's split back
  when it has one. Status and priority leave the Details form so there is
  one place to change them.
- **Images on the map are part of the label, not annotation items.** The
  detail tag becomes HTML with the comment's chosen image (`map_image`) on
  top, so it keeps the leader, the scale tiers, QGIS's placement clear of
  other tags and the "read the register directly" rule. Annotation items
  could be dragged, but would be a second copy of each comment to keep in
  step and save in the project. The comment's own text is escaped (`&`,
  `<`, `>`), so it is never read as markup and cannot load anything. The
  image is named only by the register: a file name the label checks against
  a generated-name pattern, inside the attachments folder given as a
  percent-encoded file URL (`@route_comments_attachments`). QGIS 3.40 and
  4.0 read an `<img>` width in points (measured at 96 and 300 dpi), the
  height following the image. Image and text go in separate `<div>`s,
  because QGIS keeps text after an inline image on the image's line, even
  after a `<br>`. Labels made before images are updated only when the user
  shows an image and agrees, because the default style is never rewritten
  silently.
- **Registers only gain columns.** `rc_comment.map_image` and
  `rc_reply.status_to` are added when a register is opened. Reads select
  NULL for a column an older register lacks, because Span & Slack reads
  registers without opening them for writing. *Send & close* (or *Send &
  reopen*) stores the reply and the new status in one transaction, and the
  thread shows the change. Pictures named in an import column are copied in
  with their comments, all or none.
- **Images are read at the size they are shown.** `QImageReader` reduces
  each image while decoding where the format allows (JPEG), and applies its
  EXIF orientation. Images other than JPEG above 60 MP are not decoded, and
  the viewer holds at most 3200 px on a side and one image at a time.
  Thumbnails are made one per event-loop turn into a bounded cache, which is
  emptied when the register changes, the project closes or the plugin
  unloads. Drops and pastes take local files or image data only. *Follow on
  the map* pans only when the comment is outside the middle 80 % of the
  view.
- **Messages are edited where they are read.** Every message in the thread
  can be copied, edited in place or deleted, the comment itself included
  (its text is saved with the same version check as a table edit). An edited
  reply keeps the status it set and is marked edited (`edited_utc`). A failed
  save leaves the edit open. Moving on with an open edit asks to save it, and
  the 4-second refresh waits while an edit is open. A reply records the
  status it replaced (`status_from`). Deleting the latest status-changing
  reply, while the status is still the one it set, offers to put that status
  back in the same save. Replies saved before `status_from` existed fall back
  on the status an earlier reply set, else the set's first status of the
  other kind.
- **Labels grow as you zoom in.** Routes are reviewed at overview scales,
  so by default the number shows from 1:2 000 000, the number with the
  first 24 characters from 1:250 000, and the chosen details with the map
  image from 1:50 000 (it used to be numbers from 1:100 000 and details from
  1:20 000). Each step is a rule-based label with its own scale range, and a
  step whose range is empty is left out. Where labels crowd, QGIS drops some
  and keeps comments that need attention first. Labels saved before the
  middle step existed read as two steps, so an older number range is not
  hidden under the new short line. Layers keep their steps until *Restore
  Defaults* in *Label contents…* is used, because the style is never
  rewritten silently.

## Files damaged by sync or copying (December 2026)

- **"Malformed" usually means mismatched sidecar files, not lost data.** A sync
  client uploads a GeoPackage and its `-wal` file independently, so another
  machine can hold a main file and a write-ahead log from different moments (or
  its own stale log beside a newer main file). SQLite applies the log and reports
  the result as `database disk image is malformed` or `malformed database schema`.
  The earlier recovery (checked copy, index rebuild) read through the same log and
  failed on exactly these files.
- **Recovery is a ladder into a new file** (`geopackage_health.recover`): exact
  copy; index rebuild; the main file read with its sidecars ignored
  (`immutable=1`); then a table-by-table salvage, tolerant of schema entries this
  SQLite cannot parse (`writable_schema`), keeping whichever of with/without
  sidecars holds more rows. Every result must pass the integrity check; the
  source and its sidecars are only read. A spatial index that cannot be copied
  is dropped with its triggers and extension row rather than left half-built.
- **The result states its own completeness.** Leaving the log out or skipping
  unreadable rows can lose recent edits, so the dialog says which method worked
  and never opens or adopts the file itself.
- **A mismatched log that happens to apply cleanly cannot be detected.** The
  file then opens with the other machine's state. Prevention is the only
  defence: the Burial Planner keeps the rollback journal in recognised synced
  folders as it does on network shares, and the documentation asks for one
  editor at a time. QGIS's own WAL use while layers are loaded
  (`qgis/walForSqlite3`) is a user setting the plugin does not change.
- **Sync folders are recognised by name and by the sync client's environment
  variables only.** A false negative costs nothing new; a false positive costs
  some write speed.

## Files from a newer plugin version (October 2026)

**Burial Planner handoff (December 2026).** New files and existing schema 13 files use the schema 13 section layout. A schema 13 editor already open at the time of an in-place upgrade can still replace section rows and clear newer fields. The earlier tool configuration dialog also drops slope limits it does not recognise. Keep named notes and per-tool slope limits in a separately named schema 14 GeoPackage. Take a SQLite snapshot of committed work, upgrade and check it before publishing the new filename, and keep the source available for handoff. A project using the copy follows its own plan layers. Two copies have separate edit histories.

- **A file stamped with a newer schema is refused, untouched.** A team can
  share one project while its members run different plugin versions. Before
  this release no store compared its file's `schema_version` with its own,
  so an older version wrote into a newer file. The Planner rewrites whole
  tables with its own columns, and the other stores rebuild rows and JSON
  from the keys they know, so the newer version's data was lost and the
  stamp still claimed it was there. The Burial Planner, Planner, Workbench,
  Route Comments, Span & Slack and burial data stores now refuse such a file
  when it is opened, before any table, column, backup or stamp is written
  (`schema_guard`). The message names the file and asks for the plugin
  update, and the rest of the project keeps working. The Planner and
  Workbench also refuse every write to it. The Burial Planner and Planner
  never fall back to another file or offer to move it. Released versions up
  to 1.9.0 have no such check, so teams should upgrade together.
- **Bump the schema when an older version would mishandle the change.**
  Examples: rewrites that would drop new data, a kind, mode or unit the
  older code would read as something else, or rows that must stay
  consistent. When older versions keep the change intact (a nullable
  column they carry through, a rule kind they skip with a warning), the
  newer version can write `min_compatible_version`. That key is the oldest
  schema that may still open the file, and older versions then keep
  working with it.
- **Shared project state survives a user who cannot use it.** Route Comments
  takes its map layers out of the project only when the user hides them,
  closes the register or deletes its last set. Before, a colleague whose
  share is mapped to another drive letter, who has no access, who runs an
  older version or who keeps the map off removed them on open, along with
  their style. The saved register path is absolute; when it does not resolve,
  the register is opened through the comment layer's own source, which QGIS
  resolves against the project.
- **Values a version does not know are kept or left out, never replaced.**
  - A Cable Library save keeps columns it does not know, matched by type
    name.
  - The bathymetry conventions dialog lists a newer value instead of
    resetting it to the first choice. Sampling reads an unknown unit or
    vertical convention as no data, not as metres or depth, and a newer
    mosaic manifest is an error.
  - The Workbench rule editor keeps settings and choices it does not show.
  - Burial plan layers are restyled only when their style is older.
  - A rollback over a change that also touched a table this version does
    not know is refused, instead of half done and recorded as complete.

## Span & Slack holds: buried or pinned cable (October 2026)

- **A hold is a lay control mode, not a separate constraints table.** A
  plough section is a lay operation with a tension, so one row (KP range,
  *Held*, the tension at PLDN, a name) says it all and sits in sequence with
  the surface lay rows around it. The wording stays generic (held: buried,
  clamped or anchored), as a hold serves any burial or other reason. A point
  (KP to = KP from) holds the nearest station: an anchor; a hold up to 10 m
  beyond an end of the profile holds that end, one further out is left out
  with a note. *Holds from burial* gives a first set from the RPL's burial
  events (read by the Burial Planner's RPL import, in the lay direction) or
  the Burial Planner plan when it shares the analysis's KPs.
  Post-lay burial (PLB, MFE) is not held by default: the cable lies on the
  seabed as laid until it is buried.
- **The hold's tension pulls back; nothing passes through it.** Its stations
  are laid at its tension like any touchdown, so the first held station (in
  lay order) clamps the cable laid before into the friction band: the
  PLDN pull-back, `mu w` per metre. Segments inside the hold and the one
  after it in the lay direction get a friction capacity of 1e9 N (gripped):
  later touchdowns do not reach back through it. 1e9 N is far above any
  tension yet keeps the band's running sums precise. Gripping the segment
  before it as well would have lost the pull-back, the point of the feature.
- **Shown as *Pinned*.** The user thinks of it as pinning (fixed in place:
  no lifting, no sliding). Strictly a pin is free to rotate and a buried
  length is clamped, but the route model has no bending stiffness, so they
  are the same here (the detail model keeps every pinned node on the
  seabed). Code and the saved mode key keep "held" / holds (no schema change).
  A range left blank is pinned at the lay tension there (no extra pull). The
  far end of a pinned range acts on the cable laid after it exactly as an
  anchor does (tested: the same 18.03 kN).
- **An anchor holds and does not pull.** For a point the grip is on the
  segment before it (lay order), not after: later touchdowns pull on the
  anchor station, so it shows the tension of the cable at the anchor (first
  built with the after-side grip, it showed its own Value, 1 kN, beside a
  6.4 kN pull). Its Value is not used. An anchor at the end laid first
  changes no tension (that end was always held) but gives its load, which
  the user compares with the anchor's holding capacity.
- **Pinned in the rest shape, bilateral in the detail model.** Held stations
  have infinite allowed curvature, which `cable_rest_elevation` already
  treats as anchors; the beam keeps held nodes active (reaction may be
  negative). Pull-taut windows for slack sections end at a hold, and held
  stations are never raised by them.
- **Pull-up only at a hold's ends, no soil resistance yet.** The free
  cable's tension times its upward turn, less the weight there: where the
  free cable leaves the trench (PLUP into a rise). Inside a hold the tension
  a buried cable keeps behind the share is not known, so uplift there would
  be noise; comparing with an uplift resistance (DNV-RP-F110 style) is the
  next step, with embedment and crest cut-through.
- **The highest tension for spans within limits is found without holds**
  (it is cached across live updates and depends only on the stations) and is
  not shown over a hold; next to a hold it is conservative.
- **Span store schema 2.** A version 1 build would lay a held row as route
  slack and keep it so when saving, so it must refuse the file. Version 1
  files are stamped 2 on open; there is nothing to convert.
