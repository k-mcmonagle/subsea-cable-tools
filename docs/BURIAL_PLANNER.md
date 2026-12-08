# Burial Planner

## Export the plan map

Under **Review & Export → Export**, choose **Plan map (KML / KMZ)…** or **Plan map (zipped Shapefiles)…**. The export includes the current plan's populated sections, events and hazards in WGS84. Sections follow the route between their boundary KPs. The section attributes include the Builder columns and any named notes.

KML carries section colours and widths and rendered point icons for events and hazards. Keep the generated `_icons` folder alongside a plain KML when sharing it, or choose KMZ to bundle everything into one file. Standard KML displays solid lines. QGIS line patterns and more complex renderer settings are available in the Shapefile delivery.

Extract the Shapefile ZIP into one folder. Each geometry layer has its own `.shp` and associated files. QGIS reads the matching `.qml` style on opening the layer. Other GIS applications can use its attributes for styling. DBF field names are shortened. If a text value exceeds the DBF limit, the archive also includes that layer's complete attribute table as a UTF-8 CSV.

## Plan Builder

Events and sections open in installation order. For a decreasing-KP plan the first row covers the high-KP end of the route. The Start KP and End KP cells keep their low and high bounds. Use the Sections order selector to switch views. Drag column headers to rearrange them or right-click a header to choose visible columns. Use the boundary editing actions to change the actual plan.

**Add note column…** adds a named text field to this plan. Edit it directly in the sections table. Named fields are included in the sections CSV and HTML plan report. The main Notes cell shows the latest adjustment alongside authored text. Hover for the full notes. Editing a note or replacing notes on several rows keeps each row’s automatic entries. Successive boundary moves share one summary in the table. The change log keeps each move.

When inserting a skip or burial interval, the matching outer sections inherit their parent's notes. The inserted interval gets its own adjustment record. On a merge or removal, the surviving section carries the affected notes. Different entries in a named column are identified by their former KP ranges. A normal Generate carries curated fields for unchanged ranges. **Regenerate fresh** can clear section annotations and is recorded in the change log.

Right-click a section and choose **History for this KP range…** for the changes affecting that stretch, including retired sections. In **Review & Export**, double-click a change for its before and after values, author, time and reason where recorded. Enter **KP 12.5** or **KP 12 to 14** in the change log filter to find a removed section even if there is no current row to select. Undo and rollback also appear in the log.

## Sharing plans between plugin versions

Open **Plan file…** to see the active file’s schema. New plan files use schema 13. Opening an existing schema 13 file keeps it in that format. Colleagues using the preceding schema 13 plugin can take turns editing the same GeoPackage, including ordinary notes, events and BAS rows. The updated plugin can show BAS predictions and manual slope limits on that shared file. Section merges performed by an older editor follow that editor’s note-handling rules.

Named section note columns and slope limits stored on individual tool configurations need schema 14. The first time you use either on a shared file, the planner offers **Save upgraded working copy…**. It copies all committed plans, history and layers, including committed changes still in SQLite’s write-ahead log, and checks the copy before opening it. Cancelling continues on the shared file. The same command is available from **Plan file…**, including for files already at schema 14.

The QGIS project now points at the copy. Use **Project → Save As** if colleagues still need the original project to open the schema 13 file. Edits to the two GeoPackages are independent. Agree which file holds the team’s current work. Everyone editing the schema 14 copy needs a compatible plugin. An earlier build with the file-version check will explain why it cannot open that copy.

For files older than schema 13, **Open existing plans…** offers a checked schema 13 working copy and preserves the original. An interim development build upgraded schema 13 files in place on open. Update any installation of that build before using a shared schema 13 file. If a file has already been upgraded in place, close any older editor still connected. If someone saved after the upgrade, use **Check / recover GeoPackages…** to compare the working file and its checked pre-upgrade backup. A restored backup contains work up to the time it was made. When handing off a GeoPackage, close the first editor and let the transfer finish before the next person opens it.

## Profile guides

Open **Profile guides…** from the BAS tab or the profile **View** menu. Choose a BAS column for predicted burial or lowering, predicted cover, or the study's target. Each can be shown on the ground plot, the bathymetry long profile, or both. **Plan target burial** shows the numeric target agreed in the plan. You can display it alongside the BAS target to compare them.

The guides read metres. A single value produces a step, and a range such as `1-2`, `0,5–1,0 m` or `between 1 and 2 metres` produces a shaded band. You can also map separate minimum and maximum columns. A limit such as `<0.5`, `up to 0.5 m`, `>2` or `2+` produces a dotted threshold. Its triangle points toward shallower or deeper values. An open triangle excludes the threshold and a filled triangle includes it. Hover at a KP to read the inequality. The guides preview BAS drafts and follow Apply and Revert.

For a surface geology strip, use **BAS → Generate from polygons…** and choose the classification field. If each soil type has its own polygon layer, leave the fields unchecked to use the layer names. In **Profile guides… → Seabed surface strip**, choose that BAS column. An existing classification column in an imported BAS works too. The bar shows the mapped class over its KP interval. Hover for the class and range. Areas without coverage and conflicting BAS rows leave gaps. A combined class recorded by the polygon import keeps its source label. The strip has no thickness and creates no ground-model units.

The study's vertical reference matters. Depth of lowering commonly measures from a reference seabed to the top of the cable. Depth of cover is the thickness of material above the cable, which can differ at an open or partly backfilled trench. Confirm the cable reference point and seabed surface in the study. On the long profile the plugin adds each selected offset to sampled water depth. A cover line locates the cable only where that bathymetry represents the assumed top of cover. Blank, invalid and conflicting predictions leave gaps. The bathymetry overlay also breaks at missing data and survey boundaries. [Carbon Trust CBRA guidance](https://www.carbontrust.com/sites/default/files/documents/resource/public/cable-burial-risk-assessment-guidance.pdf#page=34) · [Example project cable plan](https://marine.gov.scot/sites/default/files/2705-rpt-01-01_revised_cable_plan_redacted.pdf#page=28)

Slope limits start switched off. In **Profile guides…**, enter uphill pitch, downhill pitch and cross tilt in degrees for the plan scope, or use the configurations assigned to each burial section. Set those limits in **Burial Tools**. Uphill and downhill follow installation direction on the signed increasing-KP plot. An unconfigured tool or skip leaves a gap in tool limits. These visual guides do not change exclusion rules or calculated slopes.

## BAS and profile views

In **BAS ▸ Generate from polygons…**, choose polygon layers and optional classification fields. For polygons produced by the seabed description tool, choose `soil_description`. For separate soil-type layers, leave fields unchecked to use their layer names. Review the generated KP ranges, lengths and flagged intervals, then choose **Apply changes**. Right-click a row and choose **Go to section** to inspect it on the route.

The generation dialog shows the KP extent. With no applied scope, **Use full route and generate** uses the full route for this draft. On repeat runs, matching intervals are skipped. You can stage revised polygon values for the same interval or add selected overlaps for manual reconciliation. Existing notes stay with their rows.

In the profile’s **View** menu, tick **Bathymetry**, **Slope** and **Ground model (below seabed)** individually. They share a KP window. Drag the divider between any two visible plots to change their heights. **Find seabed** centres bathymetry vertically within the current KP window and keeps its zoom.

**Event and section lane** shows plan events and section ranges above the plots. For a registered Workbench RPL, **Event lane contents** also lets you choose repeaters, other cable bodies, crossings, alter courses and other events. Hover over a tick for its exact KP when labels are crowded. **Full-route navigator** shows the whole route with bathymetry where sampled. Drag its window to pan or either edge to zoom.

Use **View → Review RPL events and bodies…** to choose individual items for a plan. The searchable table lists named events and positions carrying remarks. It shows the matched Workbench classification, a common-name suggestion or an unclassified entry, alongside the measured plan KP, source KP and distance from the plan route. Remarks and positions over 25 m off the route require an individual selection. Unlocated rows remain available for review. **Use default for selected rows** returns those rows to the event lane filters. The choices belong to the plan and its RPL revision. For a recurring naming convention, edit the project classification rules in the Workbench assembly import menu.

If an assembly has been fitted to this RPL revision, choose that fit under **Body positions** to use its component landings. The planner uses the saved fit anchor, direction and cable-distance relationship, then measures each landing on the plan route. Where a registered route visits the same location twice, the planner uses the ordered RPL leg when it agrees with the mapped position. Fitted labels include “(fit)”. RPL geographic events still follow the lane filters, and you can explicitly include an RPL body to compare its recorded position. An unfitted assembly has no established landing KPs. Display choices do not insert burial events or modify the assembly.

Enable **View ▸ RPL cable type bar** to see the active RPL’s cable types. The bar follows colours set in the map layer’s **CableType** categories and uses the shared palette for other types. **View ▸ Cable type colours…** opens the same palette editor as the Workbench. The bar works independently of the event lane. Hover for a type and its measured KP range, or click to go to that KP on the map. Gaps are legs with no recorded cable type.

Drag the divider to resize the planning table and profiles. Click **Profiles** to fold the plots away, or **Expand** to give them the whole Planning tab. **Restore split** returns to the previous arrangement.

The HTML plan report draws its profile from the saved bathymetry, soil units and burial targets at the report’s stated KP extent. Out-of-date bathymetry is identified and omitted. Use **View ▸ Export profile image…** to capture the live view and its zoom.

Ground Model **Sources…** lists original measurement files and live placement layers. Locate a moved workbook, AGS file or layer and save its link while retaining imported CPT readings and numeric measurements. The numeric dataset's **Check…** window also opens Sources. Missing originals and investigations without KP ranges are reported separately.

For investigation measurements, see the [numeric dataset workflow](GROUND_NUMERIC_PROFILES.md) and [CPTs from AGS files](GEOTECHNICAL_CPT.md).

## Damaged or conflicting Burial Planner files

If a plan file will not open, or SQLite reports **database disk image is malformed**
or **malformed database schema**, the data is often intact. The usual cause is a
file synced or copied while QGIS had it open, which leaves it beside `-wal` / `-shm`
sidecar files from another machine or session. If the message appeared while saving,
that write failed: exclusion results can remain visible in the current session
without being saved; the planner marks them **NOT SAVED** and stops generation
after that failure. Other edits may have reached the file, so keep every candidate copy.

Keep the GeoPackage together with any `-wal`, `-shm` and `-journal` files; do not
delete those sidecars or replace a recent backup-named file with an older original
based on its name. For conflicts in a synced folder, close QGIS on all editing
machines and let the sync finish first.

Use **Burial Planner → Plan file… → Check / recover GeoPackages…** (also in the
plugin menu and the Workbench **File** menu). The current file is checked when the
window opens; add backup or conflict copies to compare SQLite integrity, saved
plan names and modification times, change-log times and stored row counts. File
timestamps alone cannot establish which copy has the intended work. The check is
available even when a plan file cannot be opened.

**Recover into a new file…** never changes the selected file. It tries, in order:

1. an exact checked copy, including committed write-ahead-log data;
2. the same copy with its indexes rebuilt;
3. the main file without its sidecar files, when those do not belong to it. Edits
   that were still in the write-ahead log are then not included;
4. a rebuild from every table and row that can still be read. Rows on damaged pages,
   and tables whose definition cannot be read, are left out and listed.

The window states which method worked and whether the result is a complete copy.
Review the recovered plans, then adopt the new file using **Open existing plans…**.
It cannot merge conflicting edits or recover changes that never saved, and a passing
SQLite check does not validate every geometry, external source link or plan decision.
**Create checked copy…** makes a standalone snapshot of a sound file for hand-off.

### Sharing a plan file

- One editor at a time. Close QGIS and let the sync or transfer finish before the
  next person opens the file.
- In a recognised synced folder, and on network shares,
  the planner does not use a write-ahead log for its own writes. QGIS still creates
  `-wal` / `-shm` files while the plan's map layers are loaded and removes them when
  the project closes. To stop that for all GeoPackages, set the QGIS setting
  `qgis/walForSqlite3` to `false` (Python console:
  `QgsSettings().setValue("qgis/walForSqlite3", False)`), then restart QGIS.
- Team sites synced to a folder named after the organisation are not recognised
  automatically; the advice above still applies there.

Starting a new file is a reasonable alternative when rebuilding is easier.
Keep working GeoPackages in an unsynced local folder with one editor at a time.
Hand off checked snapshots after closing QGIS; cloud file sync does not coordinate
concurrent database edits. Burial Planner, Workbench and Planner migrations now
require checked SQLite snapshots before changing an older schema, preserve
existing backups, and stop if a backup fails.
