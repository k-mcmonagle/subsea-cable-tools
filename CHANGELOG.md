# Changelog

<!--
Changelog guidelines (for contributors and coding agents; hidden when rendered):
- Add new entries under "## [Unreleased]", in the EXISTING subsection. Each version uses
  Added / Changed / Deprecated / Removed / Fixed / Security at most once, in that order.
  If the subsection you need is missing, create it in its place. Never append a second "### Added".
- One short, user-facing sentence per bullet (two at most), led by the tool name in bold:
  "- **Depth Profile:** ...". Say what changed for the user, not how it was done.
- No file paths, function/class names, test names, benchmarks or before/after essays.
  Engineering detail goes in the commit message; design decisions go in DECISIONS.md.
- Extend an existing bullet for the same feature instead of adding a near-duplicate.
- Always call out what users must know: changed results or sign conventions, data/format
  migrations, renamed tools or parameters, security fixes, and "beta - check outputs" caveats.
- On release: rename [Unreleased] to "[x.y.z] - YYYY-MM-DD", start a fresh [Unreleased],
  and update the compare links at the bottom of this file.
-->

All notable changes to the Subsea Cable Tools QGIS plugin are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The earlier engineering-level history (up to 1.9.0, plus unreleased work to September 2026) is archived in [docs/history/CHANGELOG-detailed-to-1.9.md](docs/history/CHANGELOG-detailed-to-1.9.md).

## [Unreleased]

### Added

- **Burial Planner** can import a CPT report list, review the matches to AGS tests and browse original PDFs and PNGs in route order.

- **Burial Planner** exports sections, events and hazards as KML, self-contained KMZ or zipped Shapefiles with QGIS styles.

- **Burial Planner — Installation Paths** can solve each planned plough run from PLDN to PLUP, with gaps at skips in the tool and tow tracks. Changing the deployment limits flags the saved paths for regeneration.

- **Translate KPs and Ranges Between RPLs:** translate KP fields, non-spatial tables, pasted lists or point/line geometry, preserving attributes and reporting ranges that need review; optionally rebuild accepted points and ranges on the new route. Available in Processing and from the KP Mouse Tool's right-click menu; numeric inputs must use the selected old route's measured KP basis, common pasted KP headers are detected automatically, and the log explains empty map outputs with feature counts and exclusion reasons.

- **Route Comments — adding, copying and renumbering:** an **Add** button in the dock adds comments by clicking the map (on the route at the nearest KP, Shift+click exactly there, drag along the route for a KP range) without the KP Mouse Tool, at a typed KP or KP range, or as a general comment with no location that can be placed on the map later. Selected comments can be copied or moved to another set or a new one; sets and whole registers can be duplicated; and *Renumber by KP* renumbers a set in KP order after a preview and confirmation, keeping the old numbers in a *Previous No.* field. Registers stay readable by earlier versions, which list general comments without showing them on the map.

- **Burial Planner — Ground Model horizons (beta - check outputs):** import interpreted horizons from 2D DXF sections, calibrate their KP and depth references, and show, rename, recolour or edit their vertices over the ground plot. Horizons are saved with the plan without changing soil classes or burial calculations; check the import preview and reference warnings before use.

- **Burial Planner — section notes and history:** add named note columns, follow splits, merges and removals by KP range, and inspect earlier values in the change log. New and existing schema 13 plans remain shareable with earlier editors, and named columns or per-tool slope limits offer a separate, checked schema 14 working copy.
- **Burial Planner — profile guides (beta — check outputs):** display BAS burial and cover predictions as steps or bands, preview BAS edits, and optionally show predictions and target against bathymetry. Slope plots can show manual limits or the assigned tool configuration’s pitch and cross-tilt limits.
- Burial Planner depth guides recognise one-sided BAS values such as `<0.5 m` and `2+`, distinguish strict and inclusive limits, and can show a BAS target alongside the plan target. A separate seabed strip shows polygon-derived BAS classes by KP.
- Burial Planner can review individual RPL events, remarks and fitted assembly bodies for each plan and RPL revision. The review shows the classification basis and both source and measured plan KPs.

### Changed

- **Burial Planner profiles** can show bathymetry, depth below seabed or both, with an optional event and section lane and a draggable full-route KP navigator. Tables and plots scroll independently. Fold or expand the profiles to work on either pane, then restore the previous split. Plough sections now read **Plough** or **Skip** and keep their existing references and status.
- **Burial Planner** now previews how saved KPs will change for Workbench revisions and project lines, and rollback restores the previous route reference. Existing risk scans and installation paths may need one rerun to verify their route geometry.
- **Burial Planner BAS** drafts sections from soil polygons over the displayed KP extent, skips matching intervals on repeat runs and lets users review changes alongside existing classifications and notes.
- **Burial Planner Risk Profile** supports zero-distance checks for on-route points, crossings and overlaps. Review line overlaps previously recorded as individual vertices when rerunning those checks.
- **Burial Planner hazard register** adds search, column filters, numeric sorting and configurable scored risk levels. Coverage uses each hazard’s recorded KP range, so a point contributes zero length.
- **Burial Planner — Plan Builder:** events and sections follow installation order by default. Sections also offer increasing and decreasing KP views and both tables have movable columns.
- **Burial Planner — older plan files:** opening a pre-schema-13 plan offers a checked working copy so colleagues can continue using the original in their existing plugin.
- **KP Mouse Tool** can display temporary, zoom-aware KP markers and leaders and shows the active RPL in its status bar. Right-click copies the clicked cursor position, the nearest route KP position, or both, with four decimal places for decimal minutes.
- **Route Comments** scopes recent registers to the current workspace, updates map highlights with layer visibility, and can merge two sets into a new set with their comments and attachments.

- **Route Comments — KP editing:** KP values use 3 decimal places (1 m), and table KPs can be edited with route validation and an old/new confirmation; derived nearest KPs open coordinate editing instead. New-comment forms, position dialogs and table KP edits preview unsaved points and ranges in blue on the map, with **Zoom to preview** in the dialogs; untouched position precision, existing registers and saved table layouts are preserved.

- **Route Comments:** edit a comment’s position in **Details** or from its table row, and select and copy its saved WGS84 coordinates, including both ends of a range. Edits check the saved route and concurrent changes and update the map geometry and nearest KP.

### Fixed

- **Shared and synced project files:** **Check / recover GeoPackages** now recovers Burial Planner, Workbench and other tool files reported as malformed after a file sync or a copy made while QGIS was open, by leaving out mismatched `-wal` / `-shm` files or rebuilding from the readable tables; it is also in the plugin menu and the Workbench **File** menu. The Burial Planner no longer uses a write-ahead log in recognised synced folders, and the Workbench reports a damaged file instead of showing "Not connected".
- **Import RPL** handles routes listed in decreasing KP order, kilometre-plus-metre KPs, and decimal coordinates with separate N/S and E/W columns. Burial targets and water depths import into their own fields.
- **Burial Planner — shared edits:** the planner checks for intervening changes before saving section edits, generation results and tool configurations, and keeps tool dialog entries available if a save is cancelled.
- **Burial Planner — CSV export:** planner CSV files identify their UTF-8 encoding for spreadsheet readers and use plain “to” for generated KP moves and target-depth ranges in the sections export.
- **Route Comments — duplicate labels:** reopening a project repairs affected plugin-generated label rules, including when an earlier plugin reapplied the style after a previous repair.
- **Burial Planner and Route Comments:** both docks open on QGIS 3.22 installations using Python 3.8 and Qt 5.12.
- **Burial Planner** protects unapplied edits when switching plans or changing the KP basis. HTML plan report figures use saved data at the stated extent and identify the depth reference.
- **Route Comments — images on the map:** images in map labels are now found beside the register the layer reads, so they keep showing when a project is opened from another folder or by another user (for example a synced folder under each user's own name) and before the dock is opened; labels made earlier are updated when the dock opens, keeping other label changes. Details and images now show at their own scale (a map set to 1:50,000), and an import that puts images on the map now offers to update labels that cannot show them and to zoom in.
- **Route Comments — route references:** comments no longer show *Route unavailable* when the project and its route file are opened from another user's or computer's folder.
- **Create Raster from XYZ / Merge MBES Rasters:** these tools now run GDAL inside QGIS instead of starting GDAL's separate programs, so they work on Windows computers whose application control policy blocks those programs (they failed with "gdal_translate failed to start" or "No rasters were created"). Outputs are unchanged.

## [2.0.0] - 2026-10-23

### Added

- **Burial Planner — Reporting (beta - check outputs):** burial graphs from the current assessment as a vector PDF (or a PNG or SVG per page, or the listing as CSV): a title block with your fields, the panels you choose with their heights and axis limits (status bar, DOL with the target, which dataset governs, water depth, pitch, roll or any tension), a set length of route per page with an overlap, optional summary pages (key figures, below-target ranges, plan sections) and a data-sources page listing every file with its checksum. The preview is the same drawing as the PDF; titles take tokens such as {plan}, {rpl} and {kp_start}; templates save in the project and export to share.
- **Burial Planner — Acquired Data and Assessment (beta - check outputs):** import burial data as it is delivered (trencher or plough logs, burial surveys; CSV, text or Excel) through a wizard: map each column to its role on a live preview (KP, DOL, time, positions, water depth, pitch, roll, tensions, any other channel), review rows, rejected rows, repeats and overlaps before anything is written, then import in the background. Every delivery is kept exactly as received in a burial data file beside the plan file; a file sent again under its name replaces the earlier one (kept), overlapping deliveries are resolved newer-first unless you choose otherwise, and every decision is recorded. *Check KPs* compares delivered KPs with the positions. The Assessment tab plots DOL (m below mean seabed level) against the plan's target depth on the plan's KPs, shallowest per metre with the latest data winning where datasets overlap, with below-target ranges, statistics per plan section, no-data stretches kept apart from shortfalls, the file and line behind every value, and a 1/5/10 m listing to CSV.
- **Route Comments:** a new dock for spatial comments on routes, added from the KP Mouse Tool's right-click menu at the nearest route point, at the cursor or over a previewed KP range, and kept in a GeoPackage register (with an images folder) that several projects can share and that is never overwritten (*New register* suggests a free name and asks before opening an existing one); comments have threaded replies, images, custom fields and free status/priority choices, can be edited straight in the table, and are searched, filtered, shown on clustered map layers (styled like any layer, with labels that grow as you zoom in (the number, then a short line, then the details) as tags on a leader line that keep clear of the comments and each other; the selected comment is ringed, a range at both ends) and imported or exported as CSV/Excel. Each comment keeps the route, revision, start KP and KP convention it was made on, and is flagged (never moved) when that route changes or is unavailable. Below the table, the selected comment's thread sits beside its images (stacked in a narrow dock), with status and priority at hand, *Send & close*, edit and delete for every message (a deleted *Send & close* can put the status back), previous / next with *Follow on the map*, and images added from files, a drop or the clipboard (Ctrl+V); a comment can show one of its images in its map label, and an import can bring an image per row.
- **Cable Lay Data Explorer — Lay Assessment (beta - check outputs):** a new tab flags KP ranges of possible suspensions, loop risk (excess slack at zero tension, payout while stopped, touchdown moving back) and cable tension above NOTS, NTTS or NPTS, from lay model solutions with the seabed from the lay model, an MBES raster or contours. Laid cable is balanced against the seabed only within the distance friction lets it slide, so a short stretch is pulled taut even when the route as a whole has slack; cable types come from the lay data, a Workbench RPL or a fitted assembly, including a joint hanging in the water. Each span gives the bend radius and seabed reaction at its supports (red below the MBR) and the highest tension that keeps spans within your limits; runs go in the background with progress and Cancel while you keep working. The seabed is sampled at each grid's own resolution along a smoothed touchdown track, and the status says what the source cannot resolve (coarse grids, contour interval, rasters meeting). Ranges link to the map and a new Seabed Profile showing where the cable rests, spans in red, a red/amber/green status bar and measurements.
- **Span & Slack Analysis (beta - check outputs):** a new planning tool rests a cable on the seabed along a Workbench RPL, a line layer, a CSV profile or a synthetic seabed, with cable types and bodies by KP (or a fitted assembly), seabed features (boulder, pipeline crossing, berm), friction by soil zone and the lay control by section (bottom tension, bottom slack, RPL slack). Move the tension or slack and the spans, supports (bend radius and reaction against the MBR), residual tension held by seabed friction, slack balance and loop risk update at once, linked to the map; a detail model adds bending stiffness and a sweep plots spans against tension. Scenarios save in a GeoPackage beside the project, and the Help tab gives the method, assumptions and references. Rows resize by dragging, with true scale (1:1), sea level, reversed KP, body labels, measurements and sortable tables; Workbench cable type labels (e.g. "SA") map to library types in the same project mapping as the Lay Assessment; *Examples* include a flat seabed with a depression that the Summary checks against the closed form. Seabed features include any custom shape (e.g. a rock berm) typed, pasted or taken from a DXF cross-section; profiles can come from a DXF drawing, and the whole scene with its graphs exports to DXF with a layer per item. *Find tension* gives the highest bottom tension that keeps spans within a target (per section if you like) and can set it as the lay control; cable protection (e.g. half-shells or articulated pipe) by KP adds weight, stiffness and its own MBR; an optional contact limit flags heavy support reactions. The raster list follows the project's layers (and the window opens another project's scenarios when one is opened), with search and *Along the route* to tick the rasters the route crosses. Plots draw smooth lines and keep your zoom when you run again; *Plots* shows or hides each plot (with a default view), an optional tooltip shows the values you choose, and the status bar names the findings under the cursor and goes to them on a click. The tool says what the seabed data can resolve: spans shorter than three data intervals (raster cells, contour crossings, profile points) are shown as indicative rather than red or amber, stretches where the data is too coarse for your reporting length are flagged, the noise filter suits itself to the data's measured point-to-point variation (*Suit the data* restores the automatic settings), and single points that may be fliers are listed. An events lane above the profile labels, at the analysis's KPs and with leaders down to the cable, the RPL's events (PLDN, repeaters, crossings…), what is in the model, Route Comments, the Burial Planner plan and your own markers (right-click the profile to add a marker or a Route Comment); items made on another KP basis are left out and said so, and an RPL repeater or crossing the model does not carry is flagged. The Slack plot shows bottom slack (0 where the cable lies on the seabed, below 0 where it bridges it) or slack over the route, the Spans table gives how much shorter each span is than the seabed under it, the cable can be coloured by slack state and loop risk, tension (% of NPTS) or what sets the tension, and friction changes update the results at once like the lay control. Lay control sections can *pin* the cable over a KP range (buried, e.g. from PLDN to PLUP, or clamped), laid at a tension that pulls back on the cable laid before it, or at a point (an anchor, whose tension is the pull of the cable on it, to compare with its holding capacity), so a long route with several burial sections runs as one; *Pin burial sections* gives a first set from the RPL's burial events or the Burial Planner plan to edit, and a Pinned tab gives the tension either side, the load each one carries and the upward pull of the cable leaving it. Not validated against field data.
- **Cable Type Library:** keep cable and rope types (manufacturer, generic type, weights, CBL / NTTS / NOTS / NPTS, MBR, bending stiffness, aliases) in a GeoPackage of your own that several projects or users can share, with CSV import and export (*Subsea Cable Tools ▸ Cable Type Library…*). Each project maps labels such as "LW" to the right library type, and saving warns if someone else changed the library meanwhile.

- **Ground Model:** numeric datasets (e.g. CPT undrained shear strength) drawn by KP and depth: measurements from a file or layer with the columns you choose, KP ranges read live from a KP-range or polygon layer (translated from the RPL they are quoted on), and a continuous ramp, equal bands or custom classes (≥ or >, < or ≤). Datasets are listed with Add, Edit, Reload, Remove, Check and Export cells. Profiles imported by earlier development builds become datasets named "… — earlier import"; choose their KP ranges again (Edit…).

- **Burial Planner — Ground Model CPTs (beta - check outputs):** import cone penetration tests from AGS 3 / AGS 4 files, joined by name to an optional position and summary table; CPTs near the route are drawn as traces at their KP, marked on the profile and map, and open as multi-track logs with a shared crosshair or colour the section by any measured or derived value. Plan GeoPackages are upgraded to schema 13 for the CPT tables (a backup is made first).
- **Import AGS CPT Data:** a new *Geotechnical* Processing group reads AGS CPTs into a locations layer and readings and strata tables, with derived parameters (qt, Rf, Ic, SBTn zone, Su, Dr) as screening values.

- **Burial Planner — Risk Profile:** new *KP-range table* check registers each row of a start/end KP table, with or without geometry (e.g. a desktop-study hazard list), as a hazard over its KP range, with Low/Medium/High risk from its text or numeric attributes or a default.

- **Burial Planner — KP-range tables:** Exclusions criteria and Risk Profile checks record the RPL their KPs are quoted on and the KP unit (km or m). KPs on another RPL are translated to the plan's route by seabed position, and stretches the translation cannot trust are listed in the analysis and scan messages; existing criteria are read on the plan's RPL and ask you to confirm it.

- **Icons:** distinct toolbar and menu icons for the Cable Route Workbench, Planner, Burial Planner, Cable Lay Data Explorer and KP settings.
- **KP settings:** new *Subsea Cable Tools ▸ KP settings…* switches KP measurement plugin-wide between Geodesic (WGS84, the default) and Cartesian grid distances (a chosen CRS, else the project CRS when projected, else the route's UTM zone), so Cartesian KP now works for routes in any CRS.
- **Burial Planner — KPs tied to the RPL:**
  - Plans on an RPL that starts at a non-zero KP now use that start KP, and the Inputs tab warns when the RPL's printed KPs differ from the measured KPs (it recognises RPLs chained on a grid).
  - *Set route* can move a plan to another RPL or revision either keeping seabed positions (every stored KP is re-referenced in one undoable edit, with a preview of the largest change) or keeping KP numbers, and the planner says when a newer revision of the plan's RPL exists.
  - Imports ask which RPL their KPs refer to and translate KPs from another RPL by seabed position.
- **Burial Planner — import a plan:** *Plan Builder ▸ Import plan* brings in an existing plan from a KP-range table (CSV, TSV or Excel in any layout) or from any RPL in the Workbench, read from its PLDN/PLUP, PLB, MFE, burial and skip events in many phrasings or from its protection-method column. Every row can be reviewed and corrected first, and the import can replace the plan or overlay only a KP window, as one undoable edit.
- **Burial Planner — multi-tool plans:** one plan can mix ploughs (PLDN/PLUP), trenchers/ROVs and the new Mass Flow Excavator type (Start/End PLB) and the new Inspection type, each section labelled by its own tool, with a continuous change of tool shown as one tool-transition boundary (*Set tool for KP range…*).
- **Burial Planner — Ground Model and BAS tabs:** soil units along the route by depth below seabed, and the Burial Assessment Study's conclusions as an editable spreadsheet-style KP-range register; both import from CSV/XLSX, can be drawn on the map beside the route and appear in the HTML report.
- **Burial Planner — KP re-referencing:** ground models, BAS registers and other KP tables delivered against another RPL revision are mapped onto the plan's route by route geometry, matched KP pairs or a constant shift, keeping the delivered KPs and flagging assumed stretches.
- **Burial Planner — target burial depth by KP range:** a plan default plus KP-range overrides (typed, picked on the map or read from the RPL), followed by the Ground Model plot, Plan Builder, exports and report.
- **Burial Planner — inputs:** *Manage inputs…* registers many layers at once from a searchable, geometry-filtered picker, and the register shows whether each input still resolves and which criteria use it, with *Edit / relink…*.
- **Burial Planner — profile:** two-point measurements, a *True scale (1:1)* view, an *Overlays* menu (including full-height Risk Profile hazard bands and an Insufficient Information filter by criterion), a readout that names the exclusions under the cursor, and a *Reading the slope panel* guide.
- **Burial Planner — attribute conditions:** risk checks and seabed-soil exclusions pick the attribute from the layer's fields and accept values, clear numeric bins and QGIS expressions; rules saved by earlier versions load and evaluate unchanged.
- **Burial Planner:** criterion bars show the KP and ranges under the cursor (right-click lists them nearest first, no-data drawn grey), and BAS number columns can show a fixed number of decimal places without changing the stored value.
- **KP Mouse Tool — depth while hovering:** with depth sampling on, the status bar and tooltip show the depth at the cursor and at its KP on the route (rasters, or the nearest contour), skipping online rasters and waiting for the mouse to stop when a source is slow. The *Configure* dialog opens wider and its depth layer table can be searched, filtered by type and sorted by any column, with likely bathymetry (bathy, MBES, depth, XYZ, DTM, contours…) listed first.
- **Densify Route Along KP Path:** a new KP Points tool writes a copy of a route with points along its KP path, so long legs draw where their KPs lie even in a latitude/longitude map; vertices, attributes and KPs are kept, with *kp_from* / *kp_to* added.
- **KP Mouse quick profile:** Space freezes and resumes the profile; repeatable two-point measurements with labelled, draggable triangles (length, X, Y, endpoint angle) and independent units; raw-cell and source views, seabed/slope shading, PNG/CSV export, a true-scale (1:1) default, route-KP axis labels and a cursor synchronised between plot and map.
- **Depth Profile:** the same on-plot measurements, vertical exaggeration, *Save PNG…* of every plot, a summary line, *Selected only*, and an *X-axis KP* option that labels a drawn line with the nearest KP on a chosen route.
- **KP axes:** profile KP axes tick at round intervals chosen from the zoom level and label to 3 decimal places; with *Route KP labels*, the KP Mouse profile places each tick where the nearest route KP takes that value.
- **Bathymetry source conventions:** per-layer depth/elevation, units, datum label and sampling settings, shared by Depth Profile, the KP Mouse Tool and the Burial Planner.
- **Save Layers to GeoPackage:** in the *Subsea Cable Tools* menu and the Layers panel right-click menu, saves the selected vector layers (including those in selected groups) into one GeoPackage and repoints the project layers at it, keeping names, styles, groups, joins and expression fields.
- **Import MDB:** a new *Save to GeoPackages in folder* option writes one GeoPackage per database instead of temporary layers, and text features gain `label_rotation` and `label_alignment` fields, with rich-text labels converted to plain text (original kept in `label_rtf`).
- **Cable Route Workbench — Compare revisions:** any two RPL revisions of a segment side by side, with statistics, mapped position and leg differences (an inserted alter course reads as one addition, not a renumbering) and CSV export.
- **Cable Route Workbench — schematic topology:** build the cable system on the system schematic (connect endpoints, add BUs, BMHs and joints, *Suggest connections…* from matching RPL end events), expand segments into their RPL sections, and see per-cable-type length totals.
- **Cable Route Workbench:** *File… ▸ Cable type colours…* sets a personal cable-type palette that follows you between projects, and RPLs can be exported to KML.
- **Cable Lay Data Explorer — Project tab:** create, open, duplicate, delete and compact the project's cable-lay GeoPackage, with an inventory of its standard layers.
- **Cable Lay Data Explorer — Manage tab:** per-source-file control of imported data: fix a wrong start date, mark rows active, standby or excluded, remove rows, fill time gaps from a second source without deleting anything, review the import/edit history, import files into any layer and enable the QGIS Temporal Controller.
- **Cable Lay Data Explorer — navigation:** two-way selection sync with the map, record stepping (Ctrl+Left/Right), pinned plot tooltips with extra fields, a status-bar readout, go-to from plots and QC findings, and an *Active rows only* view.
- **Recompute ISO Time (fix start date):** a new Cable Lay Data Import tool corrects a wrong project start date in place, without re-importing, and can remove the duplicates this reveals.
- **Cable lay GeoPackages:** every import and management edit is recorded in `import_log` / `edit_log` tables inside the GeoPackage.
- **KP Range Highlighter from CSV:** rows whose start and end KP are equal (or closer than a new threshold) are written to a second, point output instead of being dropped.
- **Cable Route Workbench — Compare RPLs ▸ Events:** pair the events of any two RPLs side by side (e.g. design vs as-laid repeaters, joints or transitions). Names that differ by a typo or extra text are matched automatically, pairs worth checking are highlighted, and any pair can be changed from a dropdown; corrections are saved with the project.
- **Cable Route Workbench — Compare RPLs ▸ Events:** filter by event type or text, set a target radius and read along-track, cross-course, radial and KP offsets with a live radial plot; export CSV, add offset lines to the map, or save an HTML report with summary statistics, a radial plot of all events, offsets along the route and one radial plot per event. *Compare with…* on an RPL opens the comparison in its own window, and either side can be any RPL in the project.

- **Catenary Calculator V2 — Steady Lay (beta - check outputs):** a new tab gives the cable angle at the chute and waterline, layback, tensions and suspended length while laying a uniform cable at a steady ship speed, with drag from the ship's speed and any current (and the touchdown offset it causes), plus a plot of cable angle against ship speed and Zajac's closed-form checks. Weights and diameter can be filled from the Cable Type Library.

### Changed

- **Cable Lay Data Explorer — Lay Assessment:** a span's length now runs from lift-off to touchdown, as in Span & Slack Analysis, not only over the part higher than the reporting gap. Spans read longer than before, more reach the 5 m reporting and 50 m red lengths, and the highest tension for spans within limits can be lower. *Span ends where the gap is under* (default 0, the exact touchdown) can count the cable as touching within a small gap, and the span support markers now sit where each span meets the seabed (they could sit far along the flat seabed).
- **KP definition (all tools):** KP is now always geodesic on WGS84 (no longer the project ellipsoid), multi-feature routes are joined in `SeqNo`/layer order without re-ordering, and between route positions every position, section and nearest point follows the geodesic (or, for grid KP, the straight grid line), whatever CRS the route is stored in. On long legs stored in latitude/longitude this moves positions onto the path the KP is measured along (they were up to 350 m off on a 100 km leg at 57°N, and further on longer legs); a map drawn in latitude/longitude still draws such legs straight in degrees, so use a projected map CRS to inspect them. See the new [KP method statement](docs/KP_METHOD.md).
- **KP — grid (Cartesian) mode:** every tool now chooses the grid the same way (the CRS set in KP settings, else the route's own projected CRS, else the project CRS, else the route's UTM zone), says which one, and warns when the route leaves the grid's area of use, where grid KP is distorted (one UTM zone over a 6,000 km route reads hundreds of kilometres long).
- **KP — routes across ±180°:** are refused with a message (split the route at 180° and give the second part the start KP of the split); KP was right, but positions on the crossing leg were wrong.
- **KP — start KP:** the KP Mouse Tool, Depth Profile, KP Plotter and Span & Slack Analysis show the start KP and let you set it (pre-filled from a Workbench RPL, with a note when it is not 0). The KP Processing tools take a *Start KP* parameter (default 0; Compare Design vs As-Laid Routes also has an *As-laid start KP*, and KP Range Highlighter's range now reads *Range start / end KP*), never read it from the data, and log the KP basis used.
- **KP Processing tools:** points, sections, crossings, area sections and depth stations now lie on the route's KP path between vertices (the geodesic), and crossing, area-listing, rule-based and outline tools chain a multi-feature route in SeqNo order like every other KP tool. Place Single KP Point no longer depends on the project CRS; it and the KP Mouse Tool now report true bearings (the WGS84 geodesic azimuth), where Place Single KP Point gave grid bearings in a projected project CRS and the KP Mouse Tool's spherical bearing could be up to 0.2° out.
- **KP basis notes:** for a route not on the WGS84 datum (e.g. ED50 or ETRS89), tools name the datum transformation QGIS uses and its stated accuracy, and warn when it is only approximate.
- **Burial Planner — results after this update:** on routes where the KP path is more than 1 m from the line as stored, exclusion analyses, the bathymetry profile and the tool path read out of date until run again; every Risk Profile scan reads out of date once, because hazard KPs beside the route changed. Stored plans, KPs and sections are unchanged.
- **Cable Route Workbench — RPL import:** the summary says when an RPL does not start at KP 0 and checks its printed KPs against the measured KPs (recognising an RPL chained on a grid).
- **KP Mouse Tool:** its *Cartesian* checkbox is now the plugin-wide KP setting (an existing tick carries over), which Depth Profile, KP Plotter, the Planner, the RPL comparison/crossing/area-listing/chartlet/outline tools and the default *Distance mode* of every KP processing tool follow.
- **Burial Planner — compatibility:** existing plans on RPLs that start at a non-zero KP are renumbered once when opened (logged and undoable); plans keep their own KP mode, so changing the global setting never renumbers a plan; existing trencher plans now read Start/End PLB instead of TRENCH_START/TRENCH_END, with stored data untouched.
- **Burial Planner — bathymetry:** set in a *Configure bathymetry…* dialog like other inputs, with every configured layer listed in the register; stored profiles now record their sources and resolution, so profiles sampled by earlier versions must be rebuilt.
- **Burial Planner — saved analysis:** the latest Exclusions recompute and Risk Profile scans are saved with the plan and marked *out of date* per criterion or check when their settings change, and a Recompute no longer changes how Plan Builder edits derive sections.
- **Burial Planner:** a simpler route picker; *New plan* no longer asks for a method; profile currency is judged on content, with the reason shown and a *Re-check* button; smaller stored profiles, faster refreshes and wider columns; the sections CSV gains `target_burial_m`.
- **Slope and profile sampling:** rasters are sampled by no-data-aware bilinear interpolation at native cells, contours keep exact crossings (conflicting depths become gaps), and slope baselines never span missing coverage or a change of source. Automatic raster slopes widen their baseline over repeated terraces and say so, and cross tilt is reported separately from a new maximum local cross slope (also available as a burial criterion).
- **Seabed length:** covered seabed length excludes unknown stretches and source seams, and covered plan length is reported separately.
- **MBES tools:** Merge MBES Rasters writes a `.sources.json` companion so engineering profiles can read the original native grids, and explains resolution and file lifetime in its log; Create Raster from XYZ warns about several soundings per cell and rejects non-finite values.
- **Cable Route Workbench:** map layers are grouped and named like the tree (*System · Segment · Revision · Lines/Points*), and *File… ▸ Organise map layers* re-files existing projects.
- **Cable Lay Data Explorer:** importing into an existing layer appends instead of rewriting the table; gap analysis and the Manage tab are much faster on large datasets; Manage edits run in the background with a cancellable progress dialog; the Manage tab comes first and *Table layer* is now *Active layer*.
- **KP Plotter:** the reverse option now reads *Table KPs are reverse KPs*.
- **Depth Profile:** right-click ▸ *Centre map on this KP* replaces panning the map on every right-click.
- **Depth Profile:** profiles and side slopes are computed in the background with a progress bar and *Cancel*, so QGIS stays responsive on long routes (results are unchanged); raster files are no longer locked after a profile, and skipped samples or contours are reported instead of silently left blank.
- **Calculate Seabed Length:** much faster on long routes; contours with Z values or in another CRS are used, and the gap between parts of a multi-part route no longer counts as seabed.
- **Processing tools:** long-running tools can be cancelled and report progress, tools warn when features or contours are skipped instead of silently leaving them out, and every tool's *Help* opens the documentation.
- **KP Mouse Tool:** much smoother on long routes; it now reads exactly the same KP as every other tool (previously it could differ by centimetres to metres inside long legs) and chains RPL legs in SeqNo order like the other tools.
- **KP Plotter:** hovering the plot no longer re-renders the whole map on every mouse move.
- **Raster sampling:** rasters are read in cached tiles with identical values, and raster files are no longer locked after a background analysis.
- **Bundled libraries** no longer override copies already installed with QGIS (for example openpyxl on QGIS 3.40), for this plugin or any other.
- **Import MDB:** the CRS is now read from each file's GeoMedia coordinate-system metadata (geographic WGS84 and WGS84 UTM zones are recognised). Every selected file is checked before anything is imported: if a CRS cannot be identified the tool stops straight away, says why, suggests the likely CRS and asks you to set it.
- **Import MDB:** *Source CRS* is now optional and only fills in where detection fails; choose *Use the Source CRS: Always* to override the file. Existing models that set it now keep the file's own CRS when it can be read, with a warning naming any disagreement.
- **Import MDB / Import Path File (.pthmdb):** a layer whose extent cannot fit its CRS (degrees labelled as metres, or the reverse) is reported after import. Path files also recognise WGS84 UTM storage and are all checked before any layer is created.
- **Compare Design vs As-Laid Routes:** events are now paired by exact name, similar name or same type nearby, in route order (exact-names-only is still an option), with event-type and text filters, an optional as-laid KP field, a target radius and an optional HTML report. New output fields are appended; existing fields are unchanged.
- **Mixed plugin versions (Burial Planner, Planner, Cable Route Workbench, Route Comments, Span & Slack Analysis, burial data files):** a file saved by a newer version of the plugin is now refused with a message asking for the update, and left untouched, instead of being written to and losing what the newer version added. Versions up to 1.9.0 cannot tell, so upgrade everyone who shares a project together.

### Deprecated

- **Import Excel RPL (legacy):** hidden from the toolbox in favour of *Import RPL*; existing models that use it keep working unchanged.

### Removed

- **Depth Profile:** the *Interpolate Between Contours* option, which had no effect (exact crossings are always used).
- **Cable Lay Simulator (3D) and BU Lowering Tool (3D):** removed from the Experimental menu. They worked in a local frame rather than on your routes, and their slack and residual-tension results were not reliable; a focused BU / final-splice deployment tool will replace them. Steady lay moves to the Catenary Calculator V2.

### Fixed

- **QGIS compatibility:** fixed plugin startup and tool-opening failures on QGIS 3.22–3.32, including cleanup when switching empty projects; map zooms in feet now use the correct minimum extent on older releases. The bundled MDB reader dependency now declares Python 3.9 support, acquired-data imports accept UTC timestamps ending in Z on Python 3.9/3.10, and profile plots no longer raise QVariant conversion errors on affected Qt5 builds.

- **Cable Lay Data Explorer — Seabed Profile:** *Measure* now places measurements; clicks on the plot did nothing before.
- **KP from a map position (KP Mouse Tool, Burial Planner, Nearest KP, Span & Slack Analysis and other tools):** on a route in latitude/longitude, a point beside the route now reads the KP of its true nearest point on the ellipsoid (within 2 mm for a point 100 m off); it could read tens of metres along the route at high latitude (about 0.4 x the distance from the line at 50°N), and could choose the wrong leg near an alter course. Points on the line are unchanged.
- **Cable Route Workbench — RPL editing:** editing a position no longer changes the KPs before it; the cumulative KPs were re-summed from rounded leg lengths, so rounding could build up along a long RPL.
- **Cable Route Workbench:** positions at an RPL KP (assembly fit, lay simulation depths) now lie on the geodesic between RPL positions (they could be 14 m off mid-way along a 20 km leg at 57°N), and Compare revisions measures offsets on the WGS84 ellipsoid instead of a sphere.
- **Depth Profile, Span & Slack Analysis and Cable Lay Data Explorer:** a route leg that cannot be measured now stops with a message naming it, instead of counting as 0 m or a length in degrees and shifting every KP after it; the Explorer's off-line check reads a multi-feature route in SeqNo order like every other KP tool.
- **Span & Slack Analysis:** a KP window on a long latitude/longitude route keeps the route's KPs (they could drift by metres), RPL legs, cable types and an assembly fit sit at measured KPs (the RPL's printed KPs are checked and noted, not used), the map marker follows the station the readout shows, and highlighted ranges follow the route around alter courses. Between positions a route in latitude/longitude now follows the geodesic (the path KP is measured along, and the one a projected map draws), so on long legs the seabed is sampled on the right track: it could be 14 m off mid-way along a 20 km leg at 57°N, and hundreds of metres on 100 km legs.
- **Span & Slack Analysis — window:** on QGIS 3, In-line bodies, Protection and the other sections inside a step now open at full height (they opened as a thin sliver), and with Windows display scaling above 100 % the hover crosshair no longer leaves trails of old lines on the plots. In a smaller window the profile no longer runs out of view under a wrapped legend, the Find tension tab scrolls instead of squeezing the sweep's plots, and the drop-down buttons and the slope axis label read clearly. *True scale (1:1)* remembered from the last session now locks the axes when the window opens (it was ticked over a plot not to scale); panning and zooming keep it, and stretching an axis with a right-button drag unticks it.
- **KP Mouse Tool:** on a Cable Route Workbench RPL line layer, KP now starts at the RPL's start KP (as in the Burial Planner), and rKP and Go to KP follow; it read the start KP lower before.
- **Burial Planner — Exclusions:** a KP range table criterion now reports rows it cannot read (wrong start/end fields, empty or non-numeric KPs) and ranges outside the scope, instead of silently firing nowhere.

- **Burial Planner profile:** show the route extent before scope is applied and use three-decimal KP tick labels on bathymetry and slope plots, avoiding scientific notation on an empty profile.

- **KP displays:** show KPs to three decimal places (1 m), keeping precise Full route bounds internally when applying scope.

- **Burial Planner:** set ordinary project line layers, including temporary routes, without Workbench RPL fields; use their measured extents for Full route scope and retain short-route precision.

- **Burial Planner on Qt6:** load the SVG report widget from its Qt6 module, including OSGeo4W builds without the QGIS wrapper, while retaining Qt5 compatibility.

- **Burial Planner:** large imports and batch edits no longer freeze QGIS, the input register lists every configured bathymetry layer rather than only the first, and an error with empty layer groups is fixed.
- **Burial Planner — KPs:** *Targets from RPL* and the RPL-depth fallback measure each position instead of using printed KPs, scope beyond the route is refused, moving the project folder no longer marks plans stale, and KP-range CSV imports work on plans laid against KP.
- **Burial Planner — re-referencing:** a constant shift no longer flags every value as extrapolated, shifts and matched pairs record their provenance, splitting a ground unit splits its delivered KPs, and a typed KP edit can no longer be undone by a later re-reference.
- **Identify RPL Crossing Points / Identify RPL Area Listing:** on looping routes, KP comes from the nearest route segment instead of the earliest one within 0.5 m.
- **Depth Profile:** no longer crashes on every raster profile (reported on QGIS 3.22) or when showing messages on QGIS 4; with Reverse KP the marker is at the right end of the route; the map marker uses the route's CRS and is removed on close.
- **Depth Profile — route and output:** a single route keeps its digitised direction, several features join end to end (with a warning for gaps), the CSV `Seabed_Length` adds up to the plotted length at bends, failure messages give the real reason, and contour profiles and the map marker are much faster.
- **Cable Route Workbench:** a style you saved is no longer overwritten when layers reload, the schematic toolbar no longer drifts while panning, crowded event labels are thinned, and the system schematic, tree and table agree on the latest revision.
- **Cable Lay Data Explorer:** Manage edits no longer silently skip rows hidden by a map filter (a layer in edit mode is refused), plot hover no longer crashes on QGIS 4, duplicate checks treat `1` and `1.0` as equal, and the append message no longer miscounts.
- **Import MDB:** UTF-16 text labels are no longer cut to their first letter, stray NUL characters are removed, geometry columns with unfamiliar names are recognised, and multi-part layers left out by default are reported with their feature count.
- **Burial Planner — plan files:** opening or checking an ordinary GeoPackage no longer changes or locks it, plan files on network shares no longer use a journal mode that is unsafe there, and creating or renaming a plan always records its change-log entry.
- **Burial Planner — deleting a plan** now also removes its ground-model and BAS rows.
- **Burial Planner — window:** closing and reopening the panel keeps it in step with the current project, and results from an analysis stopped by closing the panel are no longer applied.
- **Identify RPL Crossing Points / Identify RPL Area Listing:** no longer crash when an intersection mixes points and lines.
- **Add Depth to Point Layer / Dynamic Buffer Lay Corridor:** depths are now found from contour layers in latitude/longitude (previously every lookup silently returned no depth).
- **Compare Design vs As-Laid Routes:** the cross-track sign now follows the documented convention (+ starboard, − port); earlier versions reported it reversed, so **re-run comparisons made with an earlier version** if you rely on the sign (magnitudes are unchanged).
- **Catenary Calculator V2:** non-numeric assembly or seabed-profile cells are listed under *Warnings* instead of silently becoming zero, and the minimum bend radius check no longer passes by default where a radius cannot be computed.
- **Plugin reload:** unloading or reloading the plugin stops running solves and tasks, removes every map marker, rubber band, menu entry and toolbar button, and releases the plugin's map tools.
- **Tools that fail to open** now always say why, with details in the *Subsea Cable Tools* tab of the Log Messages panel.
- **Import Event Log:** each event now records the file it came from, so a second event log with overlapping times is no longer dropped as duplicates, and Cable Lay Data Explorer can manage event-log rows by source file.
- **Compare Design vs As-Laid Routes:** `bearing_deg` is now the true bearing; it was computed from raw coordinates and was wrong for layers in degrees away from the equator.
- **New, Open and Close project:** the KP Mouse Tool, Transit Measure, KP Plot, Depth Profile, Burial Planner, Planner, Cable Route Workbench, Cable Lay Data Explorer and Span & Slack Analysis now clear the previous project's map markers, lines, highlights, plots and running work, and no longer write into its files afterwards (edits made after a project change could land in the previous project's GeoPackage).
- **New projects:** a project that has never used the Burial Planner, Planner or Cable Route Workbench no longer gets layers or project settings from it (such as the last unsaved project's plans or routes) until you work in that tool; their plans, scenarios or RPLs are listed but not opened, and an untouched new project is no longer marked as changed.
- **KP Mouse Tool:** no Python error after New or Open, and switching it on or reconfiguring it no longer leaves hidden copies of the tool running. Its toolbar button now unticks when you pick another map tool.
- **Span & Slack Analysis:** after closing a project, the previous project's Workbench RPLs and assembly fits are no longer listed.
- **Transit Measure:** legs are measured in the map's current CRS; after opening a project in another CRS they could be far out.
- **Planner:** ending a sketch restores the current project's snapping settings, not those of the project open when the sketch began (which could crash QGIS 4).
- **Cable Lay Data Explorer — Lay Assessment:** the cable-type mapping follows the open project; the previous project's mapping was used, and could be written into the new project.
- **Burial Planner:** opening a moved project with the window open no longer adds every plan layer a second time.
- **Route Comments:** opening a shared project no longer takes the comment layers out of it when the register cannot be opened (another drive letter, no access, a newer plugin version) or the map is turned off; a register saved under another drive letter is found through the layers.
- **Cable Type Library:** saving keeps the columns a newer plugin version added to the library.
- **Bathymetry source conventions:** OK no longer resets, on every layer, a vertical convention, unit or sampling set by a newer plugin version; values in a unit or convention this version does not know are left out rather than read as metres of depth.
- **Cable Route Workbench — rules:** editing a rule keeps the settings and choices the editor does not show.
- **Burial Planner:** plan layers keep a newer plugin version's style, a rollback over a change made with a newer version is refused rather than half done, and the Acquired Data tab says why the burial data file could not be opened.

## [1.9.0] - 2026-08-29

### Added

- **Burial Planner (beta):** a new guided tool (Experimental toolbar menu) that turns an RPL plus survey data into a burial plan: which sections are buried, where burial starts and ends, and why the rest is skipped. **Beta — sanity-check outputs against your own methods before operational use.** No criteria values, turn radii or layback values are shipped; all limits are user-entered with a source reference.
  - **Exclusions:** an ordered stack of criteria (water depth; longitudinal, cross or absolute slope, optionally banded by water depth or measured over the vehicle footprint; crossings and proximity; seabed-soil polygons with optional route corridors; KP-range tables; manual ranges; data coverage) resolved into Exclusion Areas, influence zones, screening flags, Insufficient Information and candidate sections, with boundaries refined to 0.1 m and extensions in metres or multiples of water depth.
  - **Bathymetry profile:** depths along the route and at a cross offset are sampled once and stored with the plan, shown on a synced profile with longitudinal/cross/absolute slope panels, a plan-outcome strip, sea level and map hover, and flagged stale (with *Resample*) when inputs change.
  - **Burial Tools and risks:** a project registry of ploughs and trenchers with operating configurations and optional DXF footprints (drawn live on the map), per-section tool and skip-handling assignment, and Risk Profile checks that record hazards, such as course changes above a set angle, at user-defined risk levels.
  - **Installation Paths:** a planning-grade burial-tool path through every RPL course change (tangent fillets or pass-through), with a water-depth-banded turning radius, plough layback and barge track, a vessel registry with turn check and outline, manual path adjustments, a KP-vs-DCC deviation plot and per-turn diagnostics; all burial analysis and KPs stay on the RPL.
  - **Plan Builder and review:** event and section tables with confirm, lock, split, merge, delete and *Merge → Plough Section / Plough Skip*; Insufficient Information resolved as skip or burial (singly or in bulk); reasons recorded in notes and an undoable change log; CSV import/export, rule-set JSON, rules copied from Workbench assessments, optional rKP and Lat/Lon columns, and a self-contained HTML report.
  - **Plans and layers:** plans live in a per-project GeoPackage (backed up before each schema upgrade); analysis runs in the background with cancellation; each plan's layers sit in their own subgroup and are repaired when a project opens; the tool opens as a floating window.
- **Cable Route Workbench — guided RPL import:** *Import RPL (Excel/CSV)…* takes a workbook or CSV straight to a registered revision, detecting worksheet, layout, coordinate encoding, units and column mapping (with reasons and reusable profiles), validating the result and previewing it on the map; registration is rollback-safe and keeps an import audit. *Import RPL to Workbench (auto-detect)* does the same in Processing.
- **Cable Route Workbench — more import routes:** *New RPL from route line or points (KML...)...* registers a plain line or ordered points (with optional event labels) as a revision, and *Import path file (.pthmdb)...* registers a path database, optionally extracting its assemblies.
- **Cable Route Workbench — systems and make-up:** a System → Cable segment tree with an ordered physical cable make-up per segment, *Manage assemblies…*, and Table | Schematic overviews with readable pan/zoom schematics.
- **Cable Route Workbench:** RPL points classify as assembly components, geographic references or both, using rules editable in *Edit event classification rules…* (replacing the body/geographic/installation buckets; unmatched events now default to geographic), and RPL layers get standard cable-type symbology (saved as the GeoPackage default) and are restored when a project opens.
- **Import Path File (.pthmdb):** a new MDB Tools algorithm loads a path database's route, positions, segments, assembly points, corridor, side slopes and bathymetry profile, with CRS and KP units detected from the file and no Access/ODBC install needed.
- **Place Outline Along Route (KP):** a new Other Tools algorithm places a ship or tool outline at a list or series of KPs along a route, rotated to the local heading.
- **KP Mouse Tool:** several raster and contour depth layers can be used at once, and **D** toggles a live depth and slope profile along the range line.
- **BU Lowering Tool (3D) (beta):** a focused dialog for lowering a branching unit over two pre-laid legs, with a quick analytic model, a full-solver *Verify* and its own saved settings.
- **Cable Lay Simulator (3D):** a BU integration editor describes the whole Y (trunk and both legs) measured from the branching unit, laid ends can be picked on the map, and cable is drawn running over the sheave/chute arc.
- **Planner — fuel, cable and reports:** per-vessel fuel profiles with bunkers, remaining on board and cost; cable loaded/laid/recovered and cable onboard; and a Reports window (fuel, breakdowns, progress S-curve, plan vs actual, milestones and key dates, cable onboard) with saved custom reports and CSV/Excel/PNG/SVG export.
- **Planner — scheduling:** optional FS/SS/FF/SF links with lag, date constraints, milestones, critical path, backward scheduling from a required finish, baselines and actuals with an auditable progress history, and per-task speed profiles that playback follows.
- **Planner — tasks:** import from MS Project or CSV, duplicate tasks and groups, a standard-tasks library and user-defined operation types (shareable as CSV/JSON), default operations and ProtectionMethod rules for RPL imports, and *Add from RPL…* with an *Import RPL file* shortcut.
- **Planner — table and playback:** durations in days or hours, per-task distance units, manual distances for non-route tasks, one location shared by several tasks, zoom to task, a totals row, highlighted rows during playback, and task-paced or custom playback speeds.
- **Import MDB:** GeoMedia text (annotation) classes import as point layers with a `label_text` field; several files import in one run into per-file layer groups; and geometry is recovered from secondary geometry columns or explicit coordinate columns (tagged in `geometry_source`) when the primary geometry is missing.
- **Create Raster from XYZ:** true multi-file import, a per-cell *Bin Average* method and optional gap filling.
- **Depth Profile:** an optional slope evaluation window (e.g. a plough bearing length), also in KP Range Depth + Slope Summary.

### Changed

- **Slope sign convention (all tools):** along-route slope is positive when shoaling with increasing KP and side slope positive when deeper to starboard, with depth-versus-elevation data detected automatically. Depth Profile's *Invert Slope Sign* now means positive = deepening and starts unchecked, and KP Range Depth + Slope Summary's directional fields are renamed to positive magnitudes (`slope_down_max_deg`, `slope_up_max_deg`, `side_stbd_max_deg`, `side_port_max_deg`); Workbench assessment slope limits are unaffected.
- **Slope calculations:** all tools share one slope calculation over a distance-based window that never spans missing data or a change of raster and no longer reports a fabricated 0° first station; contour profiles report no data beyond the first and last crossings.
- **Import MDB:** works out of the box on any platform with a bundled Access reader (no Access driver or pyodbc), keeping ODBC as an automatic fallback; large batches use disk-backed temporary layers; the CRS parameter is now *Source CRS / CRS of coordinates in MDB* and is assigned, not transformed.
- **Merge MBES Rasters:** always keeps the finest input resolution (previously the first input's), respects each file's NoData, refuses mixed CRSs, offers nearest or bilinear resampling and warns that mosaics are for display and profiling.
- **Create Raster from XYZ:** coordinates are treated as cell centres (removing a half-cell shift), spacing is detected per axis, headers and semicolon/tab delimiters are accepted, and implausible grids or CRSs are refused with a clear message.
- **Cable Route Workbench:** *Register RPL revision* is now *Add RPL from layers* (Processing: *Add RPL Layers to Workbench*; algorithm id `register_rpl` unchanged); revisions sort numerically and you choose the revision rather than the tool guessing the latest; the dock floats as a real window; existing workbench GeoPackages upgrade in place.
- **Planner:** resources are project-level and shared by all scenarios; task-table columns can be resized, reordered and hidden; existing planner GeoPackages are upgraded in place after a backup.
- **Experimental toolbar menu:** Cable Route Workbench, Planner, Burial Planner, Cable Lay Data Explorer, Cable Lay Simulator and BU Lowering Tool share one *Experimental* toolbar dropdown; their *Subsea Cable Tools* menu entries remain.
- **Long routes:** KP lookups are indexed, so full-resolution profiles and analysis stay fast on routes of 1,000 km and more.

### Removed

- **Cable Route Workbench:** the separate Assembly Library tree root and the bar-style Straight Line Diagram, replaced by *Manage assemblies…* and the node-and-line schematics.

### Fixed

- **Cable Route Workbench:** closing or switching projects with the dock open could delete registered RPLs, with their fits and assessments, from the workbench GeoPackage; duplicate layers are no longer loaded because of path differences; the RPL Manager survives its layers being deleted; *Add RPL from layers* refuses to re-register existing workbench layers.
- **RPL import:** split degrees/minutes/hemisphere coordinates are detected reliably despite stray footer values or hemisphere-first columns.
- **Processing tools:** KP tools and 19 other algorithms no longer abort on a zero-length or null geometry, or silently drop it and shift every later KP.
- **Import MDB:** a source `Depth` column no longer discards every feature of a table; point, polygon-with-holes and multi-part GeoMedia geometries are decoded; every table reports what happened; and a hang on large table listings is fixed.
- **Burial Planner — safety:** a no-data gap can no longer be excluded away by a threshold breach interpolated across it, absolute-slope rules treat stations without cross samples as Insufficient Information, and Auto slope no longer averages short steep faces over the coarse rule step.
- **Burial Planner — reliability:** freezes on long contour routes, with many sections or on zero-length sections are fixed, as is a crash on right-clicking a table header; a background result can no longer land on another plan; save failures are reported; a duplicated plan is marked stale when its inputs change.
- **Depth Profile:** with several rasters selected, each is drawn as its own line instead of one blended line (*Plot each raster*, [#6](https://github.com/k-mcmonagle/subsea-cable-tools/issues/6)); the CSV's latitude/longitude columns no longer contain projected coordinates, and re-running *Generate* no longer reuses the previous run's coordinates.
- **Import Ship Outline (DXF):** no longer crashes when an output CRS other than EPSG:3857 is chosen.
- **KP Mouse Tool:** no longer floods the log on every mouse move after an edit session, and the live slope reads the true gradient on coarse grids.
- **Cable Lay Simulator / BU Lowering Tool quick model:** bed tension no longer decays to 0 kN, tension and geometry stay continuous through BU touchdown, non-converged frames are flagged, and the trunk no longer kinks or detaches from the BU.
- **Catenary Calculator V2:** touchdown on undulating seabed profiles is verified and falls back to a robust solve.
- **Planner:** the GeoPackage is no longer created in `C:\WINDOWS\system32` (a writable profile folder is used, and another location can be chosen); dragged tasks no longer disappear and the list auto-scrolls during a drag; a newly linked route is no longer pinned at its end; the Progress S-curve no longer crashes; the transport bar no longer jitters; GeoPackage errors no longer break the table.
- **QGIS 4 compatibility:** remaining Qt6 issues in the Cable Lay Simulator, Explorer, Workbench and KP Mouse Tool are fixed, and a layer-filter deprecation warning on QGIS 3.34+ is gone.

## [1.8.0] - 2026-07-15

Workbench and Planner schemas are versioned; the plugin backs up a GeoPackage before upgrading it.

### Added

- **Cable Route Workbench (new):** RPLs, cable assemblies and cable systems become project entities stored in a per-project workbench GeoPackage.
  - **RPL Manager:** browse registered RPLs with live position and segment tables, configure depth sources, and drag positions on the map with distances, bearings and slack recomputed live and one-step undo; slack is preserved as a percentage (planning) or as cable length (as-laid).
  - **Assembly Manager:** a library of cable and rigging assemblies, imported from catenary JSON or extracted from an RPL after reviewing its event classification, shown on a Straight Line Diagram and exportable to the catenary tools.
  - **Assembly fit:** anchor an assembly at a KP and walk it along the route's slack to get body landing positions and section spans as map layers.
  - **System topology:** connect RPLs through BU, joint and BMH nodes to form cable systems.
  - **Route Suitability / Burial Assessment:** an ordered rule stack (depth and slope thresholds, proximity, polygon attributes, KP-range tables, manual ranges) that classifies the route per installation method as allowed, risk 1–3 or excluded, with per-rule coverage bars, a styled result layer and CSV export; results go stale when the RPL is edited.
- **Register RPL into Workbench:** a new RPL Tools algorithm adds an imported RPL point/line pair to the workbench.
- **Planner (beta, new):** a dockable spatial planner for scenarios of ordered, map-linked tasks on concurrent resource lanes, stored in a per-project planner GeoPackage.
  - Tasks link to project features or to points and routes sketched on the map (with snapping, WGS84 or KP entry); distance and speed give a live duration, and predecessor/lag links and resource offsets drive the schedule. Links to external features rely on stable feature IDs and show an amber repair state if they break.
  - MS Project-style indented groups, multi-select move and delete, drag reordering and full undo/redo.
  - Multi-resource SIMOPS with cross-resource links, RPL import (whole or partial, grouped by cable type, protection method or vessel, with lay speeds), merging of adjacent route tasks, animated playback with labelled resource markers, and copy to the MS Project Entry table.

### Fixed

- **Planner:** playback markers and progress bands follow the drawn route instead of a great-circle arc between sparse vertices, while distances stay ellipsoidal.

## [1.7.0] - 2026-07-06

### Added

- **Cable Lay Simulator (3D) (beta):** the next-generation catenary tool, with an interactive software-rendered 3D view (works over RDP), synchronised profile and plan views, and CSV, 3D DXF and map-layer exports. Results are planning-grade estimates: validated against closed forms, the V2 solver and physical invariants, not against commercial software or field data; read the V3 model notes (linked from the README) before operational use.
  - **Static hang:** V2 physics in 3D with multi-segment assemblies, point bodies, seabed friction and contact on real bathymetry (including a grid sampled from a QGIS raster) and current drag, for a single span, a held branching unit or a held final bight.
  - **Steady lay:** the stationary lay configuration with drag and depth-varying current, shown beside closed-form quick answers.
  - **Operation simulation:** time-stepped branching-unit deployment, final-bight lay-down and straight lay, with a timeline scrubber.
- **Cable Lay Data Explorer:** a standalone window over one or more cable-lay layers, with a data table, configurable multi-series plots (dual axes, slope series, statistics, event and QC overlays, synced crosshair, UTC time axis, pop-out panels) and tabs for QC (time gaps, distance gaps, decimal precision, duplicates), Inspection (thresholds, off-line distance) and Processing (as-laid listings and an as-laid RPL by best fit).
- **Run Cable Lay QC:** a new *Cable Lay QC & Analysis* algorithm runs the same checks and writes a `qc_findings` layer.

### Changed

- **Create Cable Lay GeoPackage:** also creates `qc_findings` and `qc_config`, and adds the layers to the project in a group named after the GeoPackage, ordered like the import tools.

### Removed

- **Catenary Calculator (Legacy V1):** removed (marked Legacy in 1.5.1); use Catenary Calculator V2 or the Cable Lay Simulator.

### Fixed

- **Cable Lay Data Explorer:** no longer hangs on large datasets; layers load and QC runs in the background with a cancellable progress dialog; sorted tables keep selections mapped to the right records.

## [1.6.3] - 2026-07-01

### Fixed

- **Catenary Calculator V2:** on QGIS 3 the input panel can be widened again instead of clipping labels and buttons, and the Results panel can be resized against the plot (layout only, no calculation changes).

## [1.6.2] - 2026-07-01

### Security

- **Import MDB:** security-scan suppressions on the Access SQL are now placed where the QGIS plugin repository's Bandit scan recognises them; the queries were already safe (identifiers are validated and quoted, values are parameterised). The vendored plotting library's in-process SVG parsing is annotated the same way. No functional change.

## [1.6.1] - 2026-06-23

### Fixed

- **Import MDB:** Windows paths are normalised before connecting, fixing *Not a valid file name* errors with some Access ODBC drivers, and multi-vertex features are imported as lines instead of being forced to points by unreliable metadata.

## [1.6.0] - 2026-06-22

### Added

- **Cable Lay Data Import (new Processing group):** *Create Cable Lay GeoPackage* sets up the empty standard layers, and seven importers load Cable Lay Data (CSV), Event Log, Slack Log, Body Log, 3D Model Solutions, As-Laid and Plough Data into them. Each importer takes several files at once, appends to its layer in the chosen GeoPackage and removes duplicates, so re-importing a file is safe. No new dependencies.

## [1.5.1] - 2026-06-19

The one intentional behaviour change is Catenary Calculator V2's *Bottom Tension* (see Changed); KP and measurement workflows are otherwise unchanged when defaults are kept.

### Added

- **Catenary Calculator V2 — seabed:** Flat, Sloped and Profile seabed modes (profiles typed, pasted or loaded from CSV); in Profile mode the cable is automatically draped over the seabed, with free spans and on-bed sections reported.
- **Catenary Calculator V2 — assemblies:** per-segment seabed friction, bending stiffness with a minimum-bend-radius check, and buoyant segments (negative weight), with surface-piercing detection and an estimate of excess buoyancy.
- **Catenary Calculator V2 — diagnostics:** convergence and seabed-penetration reporting with a red warning banner, a warning when segments fall back to the default weight, and a hover readout of clearance, contact state and bend radius (replacing the *Query at s* input).
- **Distance mode:** KP-emitting algorithms offer Ellipsoidal (default) or Cartesian distances.
- **QGIS 4:** the plugin declares compatibility with QGIS 4 / Qt6 (`qgisMaximumVersion=4.99`).
- **Documentation:** catenary model notes stating what the V1 and V2 models do and do not represent, and a README section on distance and CRS methodology.

### Changed

- **Catenary Calculator V2:** *Bottom Tension* is now the actual cable tension at touchdown rather than its horizontal component (identical on a flat seabed); input sections are collapsible and reordered, and several labels are renamed (e.g. *Counter Reference*).
- **Distance measurement:** every tool measures through one shared helper that falls back to WGS84 when the project ellipsoid is unset.
- **CRS handling:** KP Plotter, Nearest KP and Place KP Points (depth raster) reproject mismatched inputs with a warning instead of refusing, and Translate KP Between RPLs explains its same-CRS requirement.
- **Plotting:** the catenary calculators, KP Plotter and Depth Profile use the bundled pyqtgraph instead of matplotlib, and bundled libraries are only used when QGIS lacks them.
- **Naming:** *Import Bathy MDB* is renamed *Import MDB* (algorithm id `import_mdb`), and reference-line inputs across the KP and RPL tools are labelled *Reference Line Layer* (parameter ids unchanged, so saved models keep working).

### Deprecated

- **Catenary Calculator (V1):** labelled *(Legacy)* and scheduled for removal; use Catenary Calculator V2.

### Fixed

- **Distance measurement:** an unset project ellipsoid (*None / Planimetric*) no longer silently makes "ellipsoidal" distances planar, which reported degrees as kilometres on geographic CRSs; RPL Route Comparison and other tools get the same fallback.
- **KP placement:** points placed at a KP on geographic CRSs follow the great circle, and the KP Mouse Tool range ring is a true geodesic circle.
- **Catenary Calculator V2:** touchdown now converges on undulating profiles, a stale *Water Depth* no longer distorts Profile mode, failed solves no longer corrupt the Bottom Tension input, an incomplete profile is reported instead of silently using a flat seabed, and a spurious refinement warning on slopes is gone.
- **Catenary Calculator (V1):** *Catenary Length*, *Layback* and *Top Tension* modes no longer fail for long cables, long laybacks or unachievable inputs.
- **Calculate Seabed Length:** interval mode no longer crashes, interval segments follow the route instead of straight chords, and zero coverage falls back to plan length as the warning states.
- **Import Excel RPL:** invalid DMS coordinates and mistyped column letters are reported instead of being imported or skipped silently.
- **KP Mouse Tool:** fixed QGIS 4 startup, dialog and tooltip issues, and placed points and range rings appear immediately.
- **Place KP Points from CSV:** fixed a crash introduced during the distance-helper change.
- **Other fixes:** the Dynamic Buffer (Lay Corridor) tool joins the Other Tools group, KP Plotter only offers table layers as data tables, and dock-widget cleanup is safer.

## [1.5.0] - 2026-04-26

First published release since 1.3.0, consolidating internal 1.4.x development.

### Added

- **Extract KP Ranges (Rule Based):** KP-range listings (and optional segments) from an RPL categorised by an attribute field.
- **Identify Features Intersecting RPL** (formerly *Identify RPL Lay Corridor Proximity Listing*): intersects point, line and polygon layers with an RPL, optionally trimmed to a lay corridor.
- **Identify Hazards in Lay Corridor:** proximity listings of layers against a lay corridor and RPL, with KP/DCC and lat/lon.
- **Identify RPL Crossing Points:** crossings between an RPL and asset lines, with KP, lat/lon, crossing angle and optional buffers.
- **Identify RPL Area Listing:** the RPL split at polygon edges, carrying the polygon attributes and start/end KP.
- **RPL Route Comparison** (now *Compare Design vs As-Laid Routes*): radial, along-track and cross-track offsets between design and as-laid routes.
- **Translate KP Between RPLs (Points):** translates KP values from one RPL to another.
- **Extract A/C Points from RPL:** alter-course points with KP and turn angle.
- **Merge KP Range Tables** and **Group Adjacent KP Ranges by Field:** combine KP-range tables with mismatched intervals, and merge consecutive ranges sharing a value.
- **KP Range Depth + Slope Summary:** depth and slope statistics for KP-range features from rasters or contours.
- **Export Chartlets Based on KP Range List** (now *Export KP section chartlets*): a map PNG per KP section.
- **Plot Line Segments from Table** and **Extract Lines Intersecting Polygons:** new Other Tools.
- **Catenary Calculator V2 (experimental):** multi-segment cable assemblies and bodies.

### Changed

- **KP Mouse Tool:** geodesic KP by default with an optional Cartesian mode (remembered), route length for both, right-click depth sampling, a configurable copy format and *Go to KP…*.
- **Depth Profile:** *Invert KP Axis* and *Invert Slope Axis* options (*Invert Slope* renamed *Invert Slope Sign*), optional second contour layer, multiple rasters (finest wins), a Refresh control and adaptive raster sampling.
- **Transit Measure Tool:** a Quick Buffer option.
- **Import MDB:** runs in a separate process so a driver fault cannot crash QGIS, handles mixed-geometry GeoMedia tables, loads polygons and points by default and outputs temporary layers.
- **General:** clearer Processing Toolbox groups, a minimum of QGIS 3.22, and optional plotting dependencies loaded only when needed.

### Removed

- Several in-development tools from internal 1.4.x builds are withdrawn pending further work.

### Fixed

- **Processing provider:** one failing tool no longer hides the whole toolbox.
- **Create Raster from XYZ:** GDAL availability checks and an IDW fix.
- **Import MDB:** a missing `pyodbc` gives a clear message instead of breaking the provider.
- **Plotting:** pyqtgraph is bundled, so it no longer has to be installed separately.
- **Transit Measure / Nearest KP:** cleanup fixes, and correct results on multi-segment RPLs.

## [1.3.0] - 2025-09-06

### Added

- **Import Cable Lay:** imports cable lay CSV files (day-count time, DMS coordinates) as a point layer.
- **Import Ship Outline** and **Place Ship Outlines at Points:** import a ship outline from DXF (scale, rotation, CRP offset) and place it at points, rotated to a heading field.
- **Catenary Calculator:** a basic subsea cable catenary calculator.
- **Depth Profile:** a dockable depth or slope profile from an MBES raster or contours along a route or a drawn line.
- **Transit Measure Tool:** cumulative geodesic distance along a drawn path with transit time, savable as a layer.
- New icons for the KP Plot and KP Mouse tools.

### Fixed

- **Installation:** bundled libraries such as openpyxl are always found, so no manual package installation is needed.
- **Import Excel RPL:** unreadable files give a clear error instead of crashing QGIS, the end of the RPL table is detected, and output layers are named after the source file.
- **Stability:** better cleanup of tools and plots, and a crash on QGIS exit after using the KP Mouse Tool or KP Plotter is fixed.

## [1.2.0] - 2025-07-13

### Added

- **KP Data Plotter:** a dockable plot of KP-based table data against a reference line, with crosshair, map marker and multiple fields.
- **Merge MBES Rasters** and **Create Raster from XYZ:** mosaic MBES rasters, and grid XYZ files by direct rasterization or IDW with automatic grid size.
- **KP Range Highlighter:** a `length_km` output field.
- **Import Excel RPL:** an optional *Chart No* field.

### Changed

- **Import Excel RPL:** column mappings are remembered between sessions.
- **KP Range Highlighter:** outputs only `start_kp`, `end_kp` and, when given, `custom_label`.
- **Place KP Points Along Route:** can sample depth from a raster (KPZ output), with a CRS check and out-of-extent warnings.

### Fixed

- **Import Excel RPL:** a `KeyError` when *Chart No* was not provided.
- **KP Range Highlighter:** type-conversion errors from copied source attributes.

## [1.1.0] - 2025-07-05

### Added

- **KP Mouse Tool:** a configuration dialog (any line layer as reference, distance units, Reverse KP, route metrics) with settings remembered between sessions.
- **Place KP Points Along Route**, **Place KP Points from CSV** and **Place Single KP Point:** new KP point tools.
- Step-by-step help panels for all KP tools.

### Changed

- **KP Mouse Tool:** a persistent tooltip (KP, rKP, DCC) shown only when QGIS is active, a toolbar button with a configuration menu, and continuous KP across multi-feature and multi-part routes.
- **KP Range Highlighter from CSV:** takes a table layer with KP fields picked from drop-downs, and keeps all source columns plus `source_table` / `source_line`.
- **KP Range tools** and **Nearest KP:** handle multi-segment lines, with nearest distances found segment by segment.

### Fixed

- **KP Mouse Tool:** compatibility with different QGIS versions.
- **KP Range Highlighter from CSV:** a crash and a line-length calculation error.
- **Nearest KP:** true shortest distances and KPs on multipart lines.

## [1.0.0] - 2025-04-05

### Added

- Initial release: Nearest KP, KP Range CSV, KP Range Highlighter, Import Bathy MDB and Import Excel RPL algorithms, and the KP Mouse map tool.

[Unreleased]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.9.0...v2.0.0
[1.9.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.7.0...v1.8.0
[1.7.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.6.3...v1.7.0
[1.6.3]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.6.2...v1.6.3
[1.6.2]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.6.1...v1.6.2
[1.6.1]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.6.0...v1.6.1
[1.6.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.3.0...v1.5.0
[1.3.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/k-mcmonagle/subsea-cable-tools/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/k-mcmonagle/subsea-cable-tools/releases/tag/v1.0.0
