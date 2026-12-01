# Subsea Cable Tools

Subsea Cable Tools is a personal, experimental QGIS plugin for subsea telecom and power cable data. It targets QGIS 3.22+ and QGIS 4.x and is not associated with any company.

**Check all outputs against source data and independent methods before using them for engineering or operational decisions.** Features are still being developed and may contain errors.

## Project data

The tools store project data in GeoPackages. New files are suggested in tool-specific folders beside the QGIS project. Keep a register’s attachments beside its GeoPackage when moving it. Close QGIS before moving working files, reopen them from the relevant tool, and save the relinked project. Use a local working copy when sharing files through cloud sync. [Project file locations](docs/README.md#project-files)

## Processing algorithms

Find these in the QGIS Processing Toolbox under **Subsea Cable Tools**.

### RPL tools

- **Import RPL to Workbench (auto-detect)** — detect and import an Excel or CSV route position list.
- **Import Excel RPL (legacy, deprecated)** — import an RPL with manual column mapping.
- **Add RPL Layers to Workbench** — register existing RPL point and line layers.
- **Compare Design vs As-Laid Routes** — compare event positions on two route revisions and report their offsets. [Method](docs/RPL_EVENT_COMPARISON.md)
- **Translate KP Between RPLs (Points)** — transfer point KPs between route references.
- **Translate KPs and Ranges Between RPLs** — transfer points, ranges and tabular KP data between route references. [Guide](docs/KP_TRANSLATION.md)
- **Extract A/C Points from RPL** — extract alter-course positions.
- **Identify RPL Crossing Points** — locate route crossings.
- **Identify RPL Area Listing** — list areas crossed by a route.
- **Identify Features Intersecting RPL** — list nearby or intersecting features.
- **Calculate Seabed Length** — estimate sampled route length over bathymetry.

### KP points and ranges

- **Place KP(Z) Points Along Route** — create regularly spaced route points, optionally with depth.
- **Place KP Points from CSV** — place points at KPs listed in a table.
- **Place Single KP Point** — locate one KP on a route.
- **Nearest KP** — find each point's closest route KP.
- **Densify Route Along KP Path** — a display copy of a route that draws where its KPs lie in any map CRS.
- **Add Depth to Point Layer** — sample bathymetry at existing points.
- **KP Range Highlighter** — map specified route sections.
- **KP Range Highlighter from CSV** — map sections listed in a CSV.
- **Merge KP Range Tables** — combine range tables.
- **Group Adjacent KP Ranges by Field** — join consecutive ranges with matching values.
- **Extract KP Ranges (Rule Based)** — create ranges matching selected rules.
- **KP Range Depth + Slope Summary** — summarise depth and slope by range.

### Cable lay data

- **Create Cable Lay GeoPackage** — create standard layers for imported lay data.
- **Import Cable Lay Data (CSV)** — import cable lay records.
- **Import Event Log** — import operation events.
- **Import Slack Log** — import slack records.
- **Import Body Log** — import body-position records.
- **Import 3D Model Solutions** — import model solution records.
- **Import As-Laid** — import as-laid records.
- **Import Plough Data** — import plough records.
- **Recompute ISO Time (fix start date)** — correct times after a start-date change.
- **Run Cable Lay QC** — flag gaps, duplicates and other data issues.

### Geotechnical

- **Import AGS CPT Data** — import cone penetration test locations, readings and strata from AGS 3 or AGS 4 files. [Method](docs/GEOTECHNICAL_CPT.md)

### Bathymetry and other utilities

- **Import MDB** — import GeoMedia Access feature classes, with the CRS detected from the file.
- **Import Path File (.pthmdb)** — import route and profile data from a path database.
- **Create Raster from XYZ** — grid XYZ bathymetry files.
- **Merge MBES Rasters** — combine bathymetry grids.
- **Attach descriptions to seabed polygons (experimental)** — assemble annotation fragments and associate labels with soil polygons. [Guide](docs/SEABED_DESCRIPTION_ASSEMBLY.md)
- **Dynamic Buffer (Lay Corridor)** — create a route corridor with changing width.
- **Export KP section chartlets** — export map images for route sections.
- **Extract Lines Intersecting Polygons** — select lines crossing areas.
- **Import Ship Outline (DXF)** — import a vessel outline.
- **Place Ship Outlines at Points** — position vessel outlines at map points.
- **Place Outline Along Route (KP)** — position an outline at a route KP.
- **Plot Line Segments from Table** — draw segments from tabular coordinates.

## Map and dock tools

Find these in **Plugins ▸ Subsea Cable Tools**. The main toolbar also has an **Experimental** dropdown for tools under active development.

- **KP Mouse Tool** — inspect route KP and depth, copy cursor or route coordinates, and place route comments.
- **KP Plot** — plot KP-indexed table values along a route.
- **Depth Profile** — plot bathymetry and slope along a line.
- **Catenary Calculator V2** — estimate cable shape, layback and tensions under static and steady-lay conditions. [Model notes](catenary/MODEL_NOTES.md)
- **Transit Measure** — measure a drawn path and estimate transit time.
- **Cable Route Workbench** — manage cable systems, RPL revisions, assemblies and cable type colours.
- **Planner** — build map-linked vessel and resource schedules.
- **Burial Planner** — develop and review burial plans using route, survey, ground and operational data. [Guide](docs/BURIAL_PLANNER.md)
- **Cable Lay Data Explorer** — inspect imported lay records and assess lay conditions along a route. [Method](docs/LAY_ASSESSMENT.md)
- **Span & Slack Analysis (beta)** — explore how a cable rests on the seabed and how slack and tension affect its spans. [Method](docs/SPAN_ANALYSIS.md)
- **Route Comments** — record, map and export comments on route points, KP ranges and map locations. [Guide](docs/ROUTE_COMMENTS.md)
- **Cable Type Library** — manage reusable cable and rope properties in a GeoPackage.
- **KP settings** — choose geodesic or grid-based KP measurement.
- **Save Layers to GeoPackage** — save selected project layers into one GeoPackage.

The [KP and bathymetry methods](docs/KP_AND_BATHYMETRY.md) explain distance, depth and slope conventions. The [changelog](CHANGELOG.md) records releases. Contributions and [pull requests](https://github.com/k-mcmonagle/subsea-cable-tools/pulls) are welcome. Please report bugs and suggestions in the [issue tracker](https://github.com/k-mcmonagle/subsea-cable-tools/issues).
