# Developer documentation

The top-level [README](../README.md) is the short introduction and tool list. User-facing calculation assumptions are in [KP and bathymetry methods](KP_AND_BATHYMETRY.md); release changes are in [CHANGELOG.md](../CHANGELOG.md).

## Project files

New project files suggest a subfolder beside the saved QGIS project: `burial_plans/`, `workbench/`, `planner/`, `span_analysis/`, `cable_lay/` or `route_comments/`. Choose another location in the file dialog if needed. Additional plans or scenarios use the already open GeoPackage. Existing files stay in their current locations; the plugin does not move or copy them. The cable type library keeps its shared, user-selected location.

To reorganise an existing project, close QGIS, move the GeoPackages, then reopen the project. Keeping each filename and using the suggested subfolder allows automatic recovery of recognised files. For another folder or a renamed file, open the relevant tool and use **Plan file → Open existing plans** (Burial Planner), **File → Open existing Workbench**, or the tool's **Open** action. Matching broken layers are repaired in place, keeping their IDs and styles. If QGIS shows its unavailable-layer dialog for another folder, keep the unavailable layers so the tool can relink them. Save the QGIS project after relinking. A missing saved file is not replaced with a new empty database, and ambiguous matches require you to choose the file.

Move a Route Comments register's `<filename>_attachments` folder alongside its GeoPackage so its images remain available. For an unsaved QGIS project, file suggestions use a writable QGIS profile folder instead.

## Methods

- [Burial Planner](BURIAL_PLANNER.md) — editing and tracing sections, BAS and profile guides, and recovery of plan files.
- [Seabed description assembly](SEABED_DESCRIPTION_ASSEMBLY.md) — matching imported annotation, leaders and soil polygons.

- [RPL event comparison](RPL_EVENT_COMPARISON.md) — pairing design and as-laid events, offset conventions, filters and the report.

- [Sub-bottom horizons](SUBBOTTOM_HORIZONS.md) — DXF section import, coordinate calibration, overlays and editing.

- [Numeric Ground Model datasets](GROUND_NUMERIC_PROFILES.md) — measurements, live KP ranges, colour classes, checks and export.

- [CPTs from AGS files](GEOTECHNICAL_CPT.md) — AGS 3 / AGS 4 CPT import with a position and summary table, placement along the route, traces, logs and the derived parameters.

- [KP method statement](KP_METHOD.md) — how KP is defined and calculated (geodesic and grid), assumptions, accuracy and matching other systems.
- [KP and bathymetry methods](KP_AND_BATHYMETRY.md) — KP distance, CRS, bathymetry sampling, slope and coverage conventions.

- [Lay Assessment](LAY_ASSESSMENT.md) — suspension, loop-risk and tension checks on lay data; the seabed rest model and its validation.

- [Route Comments](ROUTE_COMMENTS.md) — capturing comments from the KP Mouse Tool, route references and their conditions, the register GeoPackage, import and export.

- [Span & Slack Analysis](SPAN_ANALYSIS.md) — planning a lay against spans and loops: the shared cable-on-seabed engine (rest shape, friction and lay history, slack rule, detail model with EI), validation and references.

## Design records

- [DECISIONS.md](../DECISIONS.md) — Burial Planner implementation decisions and judgement calls. It is the authoritative record of intended behaviour; the v0.3 specification it cites is not in the repository.
- [Alter-course pull-out at plough launch](ALTER_COURSE_PULL_OUT.md) — research and proposed implementation: screen bends at an estimated bottom tension, then model lateral movement and seabed spans.

## Model notes (catenary)

- [catenary/MODEL_NOTES.md](../catenary/MODEL_NOTES.md) — Catenary Calculator V2 and its Steady Lay tab: model assumptions, equations and limits.
- [catenary/REFERENCE_DIGEST.md](../catenary/REFERENCE_DIGEST.md) — equations and constants distilled from the lay-physics references.

## History

- [history/CHANGELOG-detailed-to-1.9.md](history/CHANGELOG-detailed-to-1.9.md) — archived engineering-level history up to 1.9.0. New user-facing changes go in [CHANGELOG.md](../CHANGELOG.md).
