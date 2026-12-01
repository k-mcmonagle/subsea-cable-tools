# -*- coding: utf-8 -*-
"""Per-plan spatial layers (sections + events), symbology and project sync.

Geometry is sliced from the plan's RPL via ``RouteFrame`` (the
``assessment_output.py`` approach) and written to the plan's GeoPackage as
EPSG:4326 layers. Layers are managed exclusively by the tool: added
read-only, refreshed in place (never remove/re-add), styled with a
rule-based renderer — burial solid green, skip solid red and
insufficient-information dashed grey — directly on the source RPL geometry.

Also home to the layer-resolution helpers: registered ``bp_input`` rows are
re-resolved through ``workbench/project_layers.py`` normalised-path
comparison (never raw ``source()`` equality), and content fingerprints for
cache/staleness come from the normalised source + timestamp + feature count.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Dict, List, Optional, Sequence, Tuple

from qgis.core import (
    QgsMapLayer,
    QgsMapLayerStyle,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)

from ..plugin_log import log_exception, log_info
from ..processing.cable_lay_parsers import WKT_KEY, gpkg_layer_uri, open_gpkg_layer
from ..qgis_compat import WKB_LINESTRING, WKB_POINT
from ..workbench.project_layers import layer_name_from_source, normalised_path
from . import events as ev
from . import schema
from . import risk
from .risk_scale import DEFAULT_SCALE, RiskScale
from . import tools as tools_mod

BURIAL_GROUP = "Burial Planner"


# -- layer resolution --------------------------------------------------------


def resolve_input_layer(project: Optional[QgsProject], input_row: Dict
                        ) -> Optional[QgsMapLayer]:
    """Resolve a registered bp_input row to a live layer.

    Order: project layer id hint -> normalised-path source match across the
    project -> direct open from the stored source (layer not loaded). Returns
    None when nothing works; callers degrade to a per-rule warning.
    """
    project = project or QgsProject.instance()
    hint = input_row.get("layer_id_hint") or ""
    if hint:
        layer = project.mapLayer(hint)
        if layer is not None and layer.isValid():
            return layer
    from ..project_storage import resolve_source
    source = resolve_source(project, input_row.get("layer_source") or "")
    if source:
        want = normalised_path(source.split("|")[0])
        for layer in project.mapLayers().values():
            got = normalised_path(str(layer.source()).split("|")[0])
            if got == want and str(layer.source()).split("|")[1:] == source.split("|")[1:]:
                if layer.isValid():
                    return layer
        # Not in the project: open directly from the provider source.
        layer = QgsVectorLayer(source, input_row.get("layer_name") or "bp_input", "ogr")
        if layer.isValid():
            return layer
        raster = QgsRasterLayer(source, input_row.get("layer_name") or "bp_input")
        if raster.isValid():
            return raster
    return None


def layer_fingerprint(layer: Optional[QgsMapLayer]) -> str:
    """Content fingerprint: normalised source + timestamp + feature count."""
    if layer is None:
        return ""
    source = normalised_path(str(layer.source()).split("|")[0])
    suffix = "|".join(str(layer.source()).split("|")[1:])
    stamp = ""
    try:
        ts = layer.dataProvider().dataTimestamp()
        if ts and ts.isValid():
            stamp = ts.toString("yyyy-MM-ddTHH:mm:ss")
    except Exception:
        stamp = ""
    if not stamp:
        try:
            path = str(layer.source()).split("|")[0]
            if os.path.exists(path):
                stamp = str(int(os.path.getmtime(path)))
        except Exception:
            stamp = ""
    count = ""
    if isinstance(layer, QgsVectorLayer):
        try:
            count = str(layer.featureCount())
        except Exception:
            count = ""
    # A plan and its inputs can share a GeoPackage. Writing analysis results
    # must not invalidate every input in that file.
    stamp = layer_content_stamp(layer) or stamp
    if not _gpkg_table_parts(layer)[1]:
        path = str(layer.source()).split("|")[0]
        paths = [path, path[:-4] + ".dbf"] if path.lower().endswith(".shp") else [path]
        file_stamps = []
        for filename in paths:
            try:
                info = os.stat(filename)
                file_stamps.append((info.st_mtime_ns, info.st_size))
            except OSError:
                continue
        if file_stamps:
            stamp = repr(file_stamps)
    subset = layer.subsetString() if isinstance(layer, QgsVectorLayer) else ""
    edits = ""
    if isinstance(layer, QgsVectorLayer) and layer.isEditable() and layer.isModified():
        buffer = layer.editBuffer()
        edits = repr((buffer.changedAttributeValues(), buffer.deletedFeatureIds(),
                      {k: g.asWkt() for k, g in buffer.changedGeometries().items()},
                      {k: (f.attributes(), f.geometry().asWkt())
                       for k, f in buffer.addedFeatures().items()}))
    return f"{source}|{suffix}|{stamp}|{count}|{subset}|{edits}"


# -- bathymetry content fingerprints ------------------------------------------
#
# v2 (content-based). The v1 formula below keyed layers by project layer id
# and stamped them with the whole file's modification time, so a correctly
# sampled profile went STALE when another table in the same GeoPackage was
# edited, when a layer was re-added (new id), or when the project was
# reopened from elsewhere. v2 identifies each layer by its normalised source
# and stamps it with what actually describes its content:
#   GeoPackage table   gpkg_contents.last_change of *that* table
#   shapefile          newest of .shp / .dbf modification times
#   other files        the file modification time
# plus feature count and the sampling conventions (vertical/units/datum…).

DEPTH_FP_VERSION = "depth-v2"


def _gpkg_table_parts(layer) -> Tuple[str, str]:
    """(gpkg path, table) for a GeoPackage-backed layer, else ("", "")."""
    source = str(layer.source() or "")
    if source.upper().startswith("GPKG:"):
        # GDAL raster: GPKG:<path>:<table> (the path may contain a drive
        # letter colon, so split from the right).
        body = source[5:]
        path, _sep, table = body.rpartition(":")
        return (path, table) if path.lower().endswith(".gpkg") else ("", "")
    parts = source.split("|")
    path = parts[0]
    if not path.lower().endswith(".gpkg"):
        return "", ""
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if sep and key.strip().lower() == "layername":
            return path, value.strip()
    return path, ""


def _gpkg_last_change(path: str, table: str) -> str:
    """``gpkg_contents.last_change`` for one table (read-only, never locks
    the file for writers); "" when unavailable."""
    import sqlite3
    from urllib.request import pathname2url

    if not path or not table or not os.path.exists(path):
        return ""
    try:
        uri = "file:" + pathname2url(os.path.abspath(path)) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return ""
    try:
        row = conn.execute(
            "SELECT last_change FROM gpkg_contents WHERE table_name = ?",
            (table,)).fetchone()
        return str(row[0]) if row and row[0] else ""
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def layer_content_stamp(layer: Optional[QgsMapLayer]) -> str:
    """What changes when the layer's *content* changes (see v2 notes)."""
    if layer is None:
        return ""
    path, table = _gpkg_table_parts(layer)
    if path and table:
        stamp = _gpkg_last_change(path, table)
        if stamp:
            return "gpkg:" + stamp
    path = path or str(layer.source()).split("|")[0]
    candidates = [path]
    if path.lower().endswith(".shp"):
        candidates.append(path[:-4] + ".dbf")
    stamps = []
    for candidate in candidates:
        try:
            if os.path.exists(candidate):
                stamps.append(int(os.path.getmtime(candidate)))
        except OSError:
            continue
    return f"mtime:{max(stamps)}" if stamps else ""


def source_identity(source: str) -> str:
    """Session-independent identity of a provider source string:
    normalised path (+ ``|layername=…`` style suffix / GPKG raster table)."""
    source = str(source or "")
    if not source:
        return ""
    if source.upper().startswith("GPKG:"):
        path, _sep, table = source[5:].rpartition(":")
        if path.lower().endswith(".gpkg"):
            return f"GPKG:{normalised_path(path)}:{table}"
        return source
    head = normalised_path(source.split("|")[0])
    suffix = "|".join(source.split("|")[1:])
    return f"{head}|{suffix}" if suffix else head


def layer_identity(layer: Optional[QgsMapLayer]) -> str:
    """Session-independent identity: normalised source path + suffix."""
    if layer is None:
        return ""
    return source_identity(str(layer.source() or ""))


def find_layer_by_source(project: Optional[QgsProject], source: str,
                         want_raster: Optional[bool] = None
                         ) -> Optional[QgsMapLayer]:
    """A valid project layer with the same source identity, if any."""
    project = project or QgsProject.instance()
    from ..project_storage import resolve_source
    wanted = source_identity(resolve_source(project, source))
    if not wanted:
        return None
    for layer in project.mapLayers().values():
        if want_raster is not None and (
                isinstance(layer, QgsRasterLayer) != want_raster):
            continue
        if layer_identity(layer) == wanted and layer.isValid():
            return layer
    return None


def relink_depth_config(project: Optional[QgsProject], data: Dict
                        ) -> Tuple[Dict, List[str]]:
    """Point stale bathymetry layer ids at project layers with the stored
    source. Returns ``(config dict, relink notes)``; ``data`` is untouched.

    Sources ride in the config as ``raster_sources`` (parallel to
    ``raster_layer_ids``) and ``contour_layers[i]["source"]``; configs saved
    before they existed cannot be relinked (their ids are used as-is).
    """
    project = project or QgsProject.instance()
    out = dict(data or {})
    notes: List[str] = []
    ids = [str(i) for i in (out.get("raster_layer_ids") or [])
           if isinstance(i, str)]
    sources = [s if isinstance(s, str) else ""
               for s in (out.get("raster_sources") or [])]
    for index, layer_id in enumerate(ids):
        if project.mapLayer(layer_id) is not None:
            continue
        source = sources[index] if index < len(sources) else ""
        layer = find_layer_by_source(project, source, want_raster=True)
        if layer is not None:
            ids[index] = layer.id()
            notes.append(f"raster '{layer.name()}'")
    out["raster_layer_ids"] = ids
    contours = []
    for entry in out.get("contour_layers") or []:
        if not isinstance(entry, dict):
            continue  # corrupt entry: skip rather than break every refresh
        entry = dict(entry)
        if project.mapLayer(entry.get("layer_id") or "") is None:
            layer = find_layer_by_source(project, entry.get("source") or "",
                                         want_raster=False)
            if layer is not None:
                entry["layer_id"] = layer.id()
                notes.append(f"contours '{layer.name()}'")
        contours.append(entry)
    out["contour_layers"] = contours
    return out, notes


def depth_layer_names(project: Optional[QgsProject], depth_config
                      ) -> Dict[str, str]:
    """``{layer identity: layer name}`` for the configured (unexpanded)
    bathymetry layers — labels for stale reasons."""
    project = project or QgsProject.instance()
    names: Dict[str, str] = {}
    ids = list(depth_config.raster_layer_ids) + [
        e.get("layer_id", "") for e in depth_config.contour_layers]
    for layer_id in ids:
        layer = project.mapLayer(layer_id or "")
        if layer is not None:
            names[layer_identity(layer)] = layer.name()
    return names


def depth_layer_fingerprints(project: Optional[QgsProject], depth_config
                             ) -> Dict[str, str]:
    """``{layer identity: content fingerprint}`` of every configured
    bathymetry layer; a configured layer that cannot be found maps
    ``"missing:<id>"`` to "" so a missing layer is reported, not ignored.
    Never raises (a broken mosaic manifest becomes an ``error:`` entry)."""
    from ..bathymetry_sampling import layer_options, expand_rasters
    import json

    project = project or QgsProject.instance()
    out: Dict[str, str] = {}
    rasters = []
    for layer_id in depth_config.raster_layer_ids:
        layer = project.mapLayer(layer_id)
        if layer is None:
            out[f"missing:{layer_id}"] = ""
        else:
            rasters.append(layer)
    try:
        layers = expand_rasters(rasters)
    except Exception as exc:  # missing native mosaic sources, bad manifest
        out[f"error:{exc}"] = ""
        layers = []
    for entry in depth_config.contour_layers:
        layer = project.mapLayer(entry.get("layer_id", ""))
        if layer is None:
            out[f"missing:{entry.get('layer_id', '')}"] = ""
        else:
            layers.append(layer)
    for layer in layers:
        count = ""
        if isinstance(layer, QgsVectorLayer):
            try:
                value = int(layer.featureCount())
                count = str(value) if value >= 0 else ""
            except Exception:
                count = ""
        out[layer_identity(layer)] = "|".join([
            layer_content_stamp(layer), count,
            json.dumps(layer_options(layer), sort_keys=True)])
    return out


def depth_config_signature(depth_config) -> str:
    """The non-layer part of the bathymetry configuration."""
    import json

    fields = [str(e.get("depth_field") or "") for e in depth_config.contour_layers]
    signature = "|".join([str(depth_config.mode), str(depth_config.raster_band), json.dumps(fields)])
    if getattr(depth_config, "raster_priority", "finest") == "listed":
        signature += "|listed"
    dates = getattr(depth_config, "raster_acquired_dates", {})
    if dates:
        signature += "|acquired=" + json.dumps({source_identity(key): value for key, value in dates.items()}, sort_keys=True)
    return signature


def depth_config_fingerprint(project: Optional[QgsProject], depth_config,
                             layer_fingerprints: Optional[Dict[str, str]] = None) -> str:
    """Combined content fingerprint of every configured bathymetry layer.

    One formula shared by threshold-rule cache keys, installation paths and
    the persisted plan profile's currency check, so "the samples are
    current" and "the rule cache is current" can never disagree.
    """
    from ..bathymetry_sampling import VERSION

    layers = depth_layer_fingerprints(project, depth_config) if layer_fingerprints is None else layer_fingerprints
    order = []
    if len(depth_config.raster_layer_ids) > 1:
        # First source wins (also the tie-break for equal resolutions).
        # Persist source identities, not session-dependent QGIS layer IDs.
        project = project or QgsProject.instance()
        order = ["raster-order=" + json.dumps([
            layer_identity(project.mapLayer(layer_id)) or "missing:" + layer_id
            for layer_id in depth_config.raster_layer_ids])]
    return "|".join([DEPTH_FP_VERSION, VERSION,
                     depth_config_signature(depth_config)] + order +
                    [f"{key}={value}" for key, value in sorted(layers.items())])


def legacy_depth_config_fingerprint(project: Optional[QgsProject],
                                    depth_config) -> str:
    """The v1 fingerprint — only to recognise profiles sampled before v2
    as current (so upgrading does not mark every stored profile stale).
    Never raises."""
    if (getattr(depth_config, "raster_priority", "finest") != "finest"
            or getattr(depth_config, "raster_acquired_dates", {})):
        return ""  # legacy fingerprints cannot attest to a new priority rule
    try:
        return _legacy_depth_config_fingerprint(project, depth_config)
    except Exception:
        return ""


def _legacy_depth_config_fingerprint(project: Optional[QgsProject],
                                     depth_config) -> str:
    """v1: layer ids + whole-file mtimes (kept verbatim for comparison)."""
    from ..bathymetry_sampling import layer_options, expand_rasters, VERSION
    import json
    project = project or QgsProject.instance()
    rasters = [project.mapLayer(i) for i in depth_config.raster_layer_ids]
    layers = expand_rasters([l for l in rasters if l is not None])
    layers += [project.mapLayer(e.get('layer_id','')) for e in depth_config.contour_layers]
    return VERSION + '|' + str(depth_config.mode) + '|' + str(depth_config.raster_band) + '|' + json.dumps(depth_config.contour_layers, sort_keys=True) + '|' + '|'.join(
        layer_fingerprint(l) + json.dumps(layer_options(l), sort_keys=True) for l in layers if l is not None)


def min_raster_cell_size_m(project: Optional[QgsProject], depth_config
                           ) -> Optional[float]:
    """Smallest cell size (m) among the configured bathymetry rasters.

    Sampling finer than the raster cell re-reads the same cell — cost
    without content — so the profile step's Auto mode follows this.
    Geographic rasters are converted with a cos(latitude) approximation at
    the layer's extent centre (a sampling-step choice, not a measurement).
    Returns None when no usable raster is configured (e.g. contours only).
    """
    from ..bathymetry_sampling import native_cell_m, expand_rasters
    project = project or QgsProject.instance()
    layers = [project.mapLayer(i) for i in depth_config.raster_layer_ids]
    try:
        expanded = expand_rasters(
            [l for l in layers if isinstance(l, QgsRasterLayer) and l.isValid()])
    except Exception:  # unreadable mosaic manifest / missing native source
        return None
    return min((native_cell_m(l) for l in expanded), default=None)


def rpl_fingerprint(rpl_row: Optional[Dict], gpkg_path: str = "") -> str:
    """Stale-detection fingerprint for a Workbench RPL revision."""
    if not rpl_row:
        return ""
    return "|".join([
        str(rpl_row.get("rpl_id") or ""),
        str(rpl_row.get("modified_utc") or ""),
        str(rpl_row.get("lines_layer") or ""),
        normalised_path(gpkg_path) if gpkg_path else "",
    ])


def rpl_fingerprint_core(fingerprint: str) -> str:
    """The RPL fingerprint without the Workbench file location, so moving or
    copying a project folder never makes a plan look stale."""
    parts = (fingerprint or "").split("|")
    return "|".join(parts[:3]) if len(parts) >= 4 else (fingerprint or "")


def route_geometry_fingerprint(route) -> str:
    """Content hash of a RouteFrame's WGS84 geometry (7 dp ≈ 1 cm).

    Rounded WKT keeps the hash stable across sessions (no ulp-level
    transform noise) while any real vertex move changes it.
    """
    import hashlib

    digest = hashlib.sha1()
    for geom in getattr(route, "geometries", None) or []:
        try:
            digest.update(geom.asWkt(7).encode("ascii", "ignore"))
        except Exception:
            continue
        digest.update(b";")
    try:
        digest.update(f"{float(route.total_length_km):.6f}".encode("ascii"))
        # A different start KP renumbers every station: derived results
        # (analysis, profile, paths) keyed on this hash must go stale.
        start = float(getattr(route, "start_kp_km", 0.0) or 0.0)
        if start:
            digest.update(f"@{start:.6f}".encode("ascii"))
    except (AttributeError, TypeError, ValueError):
        pass
    return "geom:" + digest.hexdigest()[:20]


# -- writing -----------------------------------------------------------------


ALL_PLAN_LAYER_PARTS = ("sections", "events", "hazards", "ground", "bas")


def point_at_saved_kp(route, kp: float):
    """Allow for rounding to displayed KP precision at the ends of a route."""
    if route is None or kp < route.start_kp_km - 0.0005 or kp > route.end_kp_km + 0.0005:
        return None
    return route.point_at_kp(kp, clamp=True)


def _section_wkt(route, start_kp: float, end_kp: float,
                 cache: Optional[Dict]) -> Optional[str]:
    """Route-slice WKT for a section, memoised across refreshes.

    Slicing + WKT serialisation of long route segments is the dominant CPU
    cost of a layer refresh; only the edited section's geometry actually
    changes, so unchanged (start, end) pairs come from the cache. The cache
    is owned by the caller and cleared whenever the route changes.
    """
    key = (round(float(start_kp), 9), round(float(end_kp), 9))
    if cache is not None and key in cache:
        return cache[key]
    geom = route.extract_segment(float(start_kp), float(end_kp)) \
        if route else None
    wkt = None if geom is None or geom.isEmpty() else geom.asWkt()
    if cache is not None:
        cache[key] = wkt
    return wkt


def write_plan_layers(store, plan: Dict, sections: Sequence[Dict],
                      events: Sequence[Dict], route,
                      hazards: Optional[Sequence[Dict]] = None,
                      risk_checks: Optional[Sequence[Dict]] = None,
                      tools: Optional[Sequence[Dict]] = None,
                      parts: Optional[Sequence[str]] = None,
                      segment_wkt_cache: Optional[Dict] = None,
                      ground_units: Optional[Sequence[Dict]] = None,
                      ground_classes: Optional[Sequence[Dict]] = None,
                      bas_rows: Optional[Sequence[Dict]] = None,
                      bas_columns: Optional[Sequence[Dict]] = None
                      ) -> Tuple[str, str]:
    """Write/overwrite the plan's sections + events (+ hazards, ground
    model, BAS) layers.

    ``parts`` limits the rewrite to the named layers ("sections", "events",
    "hazards", "ground", "bas") — an edit that touched only one dataset
    must not pay for rewriting the others. None keeps the historic
    write-everything behaviour. The ground/BAS overlays are written only
    when their rows are passed (None skips them, as for hazards).
    """
    wanted = set(parts) if parts is not None else set(ALL_PLAN_LAYER_PARTS)
    # Sections without their own tool use the plan default tool's type.
    method = tools_mod.plan_label_method(plan, tools or [])
    event_label_map = ev.event_labels(events or [], sections or [], method)
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    sections_name = schema.sections_layer_name(*base_args)
    events_name = schema.events_layer_name(*base_args)

    refs = schema.section_refs(sections,
                               int(plan.get("direction") or 1), method) \
        if "sections" in wanted else {}
    section_rows: List[Dict] = []
    for section in sections if "sections" in wanted else []:
        wkt = _section_wkt(route, float(section.get("start_kp") or 0.0),
                           float(section.get("end_kp") or 0.0),
                           segment_wkt_cache)
        if not wkt:
            continue
        section_rows.append({
            "section_ref": refs.get(str(section.get("section_id") or ""), ""),
            "section_id": section.get("section_id") or "",
            "plan_id": section.get("plan_id") or "",
            "kind": section.get("kind") or "",
            "start_kp": section.get("start_kp"),
            "end_kp": section.get("end_kp"),
            "length_km": section.get("length_km"),
            "state": section.get("state") or "",
            "conclusion": schema.CONCLUSION_LABELS.get(
                section.get("conclusion") or "", section.get("conclusion") or ""),
            "confidence": section.get("confidence") or "",
            "reasons": section.get("reason_json") or "",
            "tool": tools_mod.section_tool_display(section, plan, tools or []),
            "skip_handling": schema.SKIP_HANDLING_LABELS.get(
                section.get("skip_handling") or "", "")
            if section.get("kind") == schema.SECTION_SKIP else "",
            "notes": section.get("notes") or "",
            WKT_KEY: wkt,
        })

    event_rows: List[Dict] = []
    for event in events if "events" in wanted else []:
        point = point_at_saved_kp(route, float(event.get("kp") or 0.0))
        if point is None:
            continue
        event_rows.append({
            "event_id": event.get("event_id") or "",
            "plan_id": event.get("plan_id") or "",
            "seq": int(event.get("seq") or 0),
            "event_type": event.get("event_type") or "",
            "label": event_label_map.get(str(event.get("event_id") or ""))
            or ev.event_label(event.get("event_type") or "", method),
            "kp": event.get("kp"),
            "lat": event.get("lat"),
            "lon": event.get("lon"),
            "depth_m": event.get("depth_m"),
            "source": event.get("source") or "",
            "status": event.get("status") or "",
            "locked": int(event.get("locked") or 0),
            "notes": event.get("notes") or "",
            WKT_KEY: f"POINT ({point.x()} {point.y()})",
        })

    if "sections" in wanted:
        store.write_spatial_layer(sections_name, schema.SECTIONS_LAYER_FIELDS,
                                  WKB_LINESTRING, section_rows)
    if "events" in wanted:
        store.write_spatial_layer(events_name, schema.EVENTS_LAYER_FIELDS,
                                  WKB_POINT, event_rows)

    if hazards is not None and "hazards" in wanted:
        scale = RiskScale.from_plan(plan)
        check_names = {str(c.get("check_id") or ""): (c.get("name") or "")
                       for c in (risk_checks or [])}
        hazard_rows: List[Dict] = []
        for hazard in hazards:
            lat, lon = hazard.get("lat"), hazard.get("lon")
            if (lat is None or lon is None) and route is not None:
                try:
                    start = float(hazard.get("kp") or 0.0)
                    end = float(hazard.get("end_kp") or start)
                except (TypeError, ValueError):
                    continue
                point = point_at_saved_kp(route, (start + end) / 2.0)
                if point is None:
                    continue
                lat, lon = point.y(), point.x()
            if lat is None or lon is None:
                continue
            hazard_rows.append({
                "hazard_id": hazard.get("hazard_id") or "",
                "plan_id": hazard.get("plan_id") or "",
                "label": hazard.get("label") or "",
                "check": check_names.get(str(hazard.get("check_id") or ""),
                                         "manual"),
                "kp": hazard.get("kp"),
                "end_kp": hazard.get("end_kp"),
                "offset_m": risk.measured_offset(hazard),
                "crossing": int(hazard.get("crossing") or 0),
                "crossing_angle_deg": hazard.get("crossing_angle_deg"),
                "risk": hazard.get("risk") or "",
                "risk_label": scale.label(hazard.get("risk")),
                "risk_score": scale.scores.get(hazard.get("risk")),
                "status": hazard.get("status") or "",
                "source": hazard.get("source") or "",
                "notes": hazard.get("notes") or "",
                WKT_KEY: f"POINT ({lon} {lat})",
            })
        store.write_spatial_layer(schema.hazards_layer_name(*base_args),
                                  schema.HAZARDS_LAYER_FIELDS,
                                  WKB_POINT, hazard_rows)

    if ground_units is not None and "ground" in wanted:
        store.write_spatial_layer(
            schema.ground_layer_name(*base_args), schema.GROUND_LAYER_FIELDS,
            WKB_LINESTRING,
            _ground_layer_rows(plan, ground_units, ground_classes or [],
                               route, segment_wkt_cache))

    if bas_rows is not None and "bas" in wanted:
        from . import bas_model

        columns = bas_model.normalise_columns(bas_columns or [])
        store.write_spatial_layer(
            schema.bas_layer_name(*base_args), bas_model.layer_fields(columns),
            WKB_LINESTRING,
            _bas_layer_rows(plan, bas_rows, columns, route, segment_wkt_cache))
    return sections_name, events_name


def _route_window(route, plan: Dict) -> Tuple[float, float]:
    """The KP window overlays are clipped to: the plan scope when set,
    else the whole route."""
    try:
        first = float(getattr(route, "start_kp_km", 0.0) or 0.0)
        total = float(getattr(route, "end_kp_km", route.total_length_km))
    except (AttributeError, TypeError, ValueError):
        first, total = 0.0, 0.0
    try:
        lo = float(plan.get("scope_start_kp") or 0.0)
        hi = float(plan.get("scope_end_kp") or 0.0)
    except (TypeError, ValueError):
        lo, hi = 0.0, 0.0
    lo, hi = sorted((lo, hi))
    if hi - lo <= 1e-9:
        return first, total
    return max(first, lo), (min(hi, total) if total > 0 else hi)


def _ground_layer_rows(plan: Dict, units: Sequence[Dict], classes: Sequence[Dict],
                       route, cache: Optional[Dict]) -> List[Dict]:
    """Seabed-class and target-depth-class runs as route slices.

    Runs come from ``ground_model.class_runs`` (exact at unit boundaries,
    sampled along sloping horizons) so overlapping units at different
    depths never stack on the map: each horizon is one clean ribbon.
    """
    from . import ground_model

    if route is None or not units:
        return []
    lo, hi = _route_window(route, plan)
    if hi - lo <= 1e-9:
        return []
    from . import target_depth

    by_code = ground_model.class_lookup(classes)
    # (horizon, depth, window start, window end): the seabed over the whole
    # window, then the target horizon per target run (KP-range overrides
    # probe at their own depth).
    horizons = [("seabed", 0.0, lo, hi)]
    for start, end, depth in target_depth.target_runs(
            target_depth.plan_default(plan), target_depth.plan_ranges(plan),
            lo, hi):
        if depth is not None and depth > 0:
            horizons.append(("target", depth, start, end))
    rows: List[Dict] = []
    plan_id = plan.get("plan_id") or ""
    for horizon, depth, win_lo, win_hi in horizons:
        for start, end, code, count in ground_model.class_runs(
                units, depth, win_lo, win_hi):
            wkt = _section_wkt(route, start, end, cache)
            if not wkt:
                continue
            cls = by_code.get(code.casefold())
            rows.append({
                "plan_id": plan_id, "horizon": horizon, "depth_m": depth,
                "start_kp": start, "end_kp": end, "length_km": end - start,
                "soil_class": code,
                "class_label": ground_model.label_for(code, by_code),
                "group": str(cls.get("group") or "") if cls else ground_model.guess_group(code),
                "color": ground_model.color_for(code, by_code),
                "unit_count": int(count),
                WKT_KEY: wkt,
            })
    return rows


def _bas_layer_rows(plan: Dict, bas_rows: Sequence[Dict], columns: Sequence[Dict],
                    route, cache: Optional[Dict]) -> List[Dict]:
    from . import bas_model

    if route is None or not bas_rows:
        return []
    try:
        first = float(getattr(route, "start_kp_km", 0.0) or 0.0)
        total = float(getattr(route, "end_kp_km", route.total_length_km))
    except (AttributeError, TypeError, ValueError):
        first, total = 0.0, 0.0
    rows: List[Dict] = []
    plan_id = plan.get("plan_id") or ""
    for raw in bas_rows:
        row = bas_model.decode_row(raw)
        if row["start_kp"] is None or row["end_kp"] is None:
            continue
        # Clip to the route: a register can extend past either end of the
        # RPL it was delivered against (or be off-route entirely after a
        # bad re-reference) — never let that raise or draw garbage.
        start = max(first, row["start_kp"])
        end = min(total, row["end_kp"]) if total > 0 else row["end_kp"]
        if end - start <= 1e-9:
            continue
        wkt = _section_wkt(route, start, end, cache)
        if not wkt:
            continue
        feature = {
            "row_id": row.get("row_id") or "", "plan_id": plan_id,
            "start_kp": row["start_kp"], "end_kp": row["end_kp"],
            "length_km": row["end_kp"] - row["start_kp"],
            "src_start_kp": row.get("src_start_kp"),
            "src_end_kp": row.get("src_end_kp"),
            "src_rpl": row.get("src_rpl") or "",
            "rereference_flags": row.get("rereference_flags") or "",
            "notes": row.get("notes") or "",
            WKT_KEY: wkt,
        }
        feature.update(bas_model.layer_values(row, columns))
        rows.append(feature)
    return rows


# -- styling -----------------------------------------------------------------

_SECTION_STYLES = {
    schema.SECTION_BURIAL: {"color": "#1b7f3b", "width": "1.8", "style": "solid",
                            "label": "Burial"},
    schema.SECTION_SKIP: {"color": "#d62728", "width": "1.4", "style": "solid",
                          "label": "Skip"},
    schema.SECTION_INSUFFICIENT: {"color": "#9e9e9e", "width": "1.4", "style": "dash",
                                  "label": "Insufficient Information"},
}


def apply_sections_style(layer) -> None:
    try:
        from qgis.core import QgsLineSymbol, QgsRuleBasedRenderer
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return
    root = QgsRuleBasedRenderer.Rule(None)
    for kind, style in _SECTION_STYLES.items():
        symbol = QgsLineSymbol.createSimple({
            "color": style["color"], "width": style["width"],
            "line_style": style["style"],
        })
        child = QgsRuleBasedRenderer.Rule(symbol)
        child.setLabel(style["label"])
        child.setFilterExpression(f"\"kind\" = '{kind}'")
        root.appendChild(child)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.triggerRepaint()


def apply_events_style(layer) -> None:
    """Distinct start/end symbols; candidate hollow, confirmed filled,
    conflict red; labelled ``<label> KP xx.xxx``."""
    try:
        from qgis.core import (
            QgsMarkerSymbol,
            QgsPalLayerSettings,
            QgsRuleBasedRenderer,
            QgsTextFormat,
            QgsVectorLayerSimpleLabeling,
        )
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return

    def marker(name: str, fill: str, outline: str) -> "QgsMarkerSymbol":
        return QgsMarkerSymbol.createSimple({
            "name": name, "color": fill, "outline_color": outline,
            "outline_width": "0.4", "size": "3.4",
        })

    root = QgsRuleBasedRenderer.Rule(None)
    for event_type, shape in ((schema.EVENT_BURIAL_START, "triangle"),
                              (schema.EVENT_BURIAL_END, "triangle")):
        type_rule = QgsRuleBasedRenderer.Rule(None)
        type_rule.setLabel("Start" if event_type == schema.EVENT_BURIAL_START else "End")
        type_rule.setFilterExpression(f"\"event_type\" = '{event_type}'")
        angle = "180" if event_type == schema.EVENT_BURIAL_START else "0"
        for status, fill, outline in (
                (schema.EVENT_STATUS_CANDIDATE, "255,255,255,0", "#1b7f3b"),
                (schema.EVENT_STATUS_CONFIRMED, "#1b7f3b", "#0e4d22"),
                (schema.EVENT_STATUS_CONFLICT, "#d62728", "#7a1416")):
            symbol = marker(shape, fill, outline)
            try:
                symbol.symbolLayer(0).setAngle(float(angle))
            except Exception:
                pass
            child = QgsRuleBasedRenderer.Rule(symbol)
            child.setLabel(status)
            child.setFilterExpression(f"\"status\" = '{status}'")
            type_rule.appendChild(child)
        root.appendChild(type_rule)
    layer.setRenderer(QgsRuleBasedRenderer(root))

    try:
        settings = QgsPalLayerSettings()
        settings.fieldName = "\"label\" || ' KP ' || format_number(\"kp\", 3)"
        settings.isExpression = True
        text_format = QgsTextFormat()
        font = text_format.font()
        font.setPointSize(8)
        text_format.setFont(font)
        settings.setFormat(text_format)
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)
    except Exception:
        pass
    layer.triggerRepaint()


_RISK_SCALE_PROPERTY = "SubseaCableTools/burialRiskScale"


def apply_hazards_style(layer, scale=None) -> None:
    """Risk-coloured markers; crossings ring-outlined; labelled by name."""
    try:
        from qgis.core import (
            QgsMarkerSymbol,
            QgsPalLayerSettings,
            QgsRuleBasedRenderer,
            QgsTextFormat,
            QgsVectorLayerSimpleLabeling,
        )
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return
    if scale is None:
        stored = layer.customProperty(_RISK_SCALE_PROPERTY, "")
        try:
            scale = RiskScale.from_settings({"risk_scale": json.loads(stored)}) if stored else DEFAULT_SCALE
        except (TypeError, ValueError):
            scale = DEFAULT_SCALE
    root = QgsRuleBasedRenderer.Rule(None)
    for level in (*reversed(scale.levels), ""):
        symbol = QgsMarkerSymbol.createSimple({
            "name": "circle", "color": scale.colors[level],
            "outline_color": "#40282828", "outline_width": "0.3",
            "size": "3.0",
        })
        child = QgsRuleBasedRenderer.Rule(symbol)
        child.setLabel(scale.caption(level))
        child.setFilterExpression(f"\"risk\" = '{level}'")
        root.appendChild(child)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    layer.setCustomProperty(_RISK_SCALE_PROPERTY, json.dumps(scale.rows()))
    try:
        settings = QgsPalLayerSettings()
        settings.fieldName = "\"label\" || ' KP ' || format_number(\"kp\", 3)"
        settings.isExpression = True
        text_format = QgsTextFormat()
        font = text_format.font()
        font.setPointSize(8)
        text_format.setFont(font)
        settings.setFormat(text_format)
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(False)  # off by default; user can enable
    except Exception:
        pass
    layer.triggerRepaint()


def apply_cpt_style(layer) -> None:
    """CPT locations: a crossed circle (the usual CPT symbol), labelled with
    the CPT name; identify shows name, water depth and penetration."""
    try:
        from qgis.core import (
            QgsMarkerSymbol,
            QgsPalLayerSettings,
            QgsSingleSymbolRenderer,
            QgsTextBufferSettings,
            QgsTextFormat,
            QgsVectorLayerSimpleLabeling,
        )
        from qgis.PyQt.QtGui import QColor
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return
    symbol = QgsMarkerSymbol.createSimple({
        "name": "circle", "color": "255,255,255,230", "outline_color": "#7a1f5c",
        "outline_width": "0.5", "size": "3.2"})
    try:
        from qgis.core import QgsSimpleMarkerSymbolLayer
        cross = QgsSimpleMarkerSymbolLayer.create({
            "name": "cross2", "color": "#7a1f5c", "outline_color": "#7a1f5c",
            "outline_width": "0.45", "size": "2.6"})
        symbol.appendSymbolLayer(cross)
    except Exception:
        pass
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    try:
        layer.setDisplayExpression(
            "concat(\"name\", ' — water depth ', coalesce(format_number(\"water_depth_m\", 1), '?'),"
            " ' m, penetration ', coalesce(format_number(coalesce(\"final_depth_m\", \"max_depth_m\"), 2), '?'), ' m')")
    except Exception:
        pass
    try:
        settings = QgsPalLayerSettings()
        settings.fieldName = "name"
        settings.isExpression = False
        text_format = QgsTextFormat()
        font = text_format.font()
        font.setPointSize(8)
        text_format.setFont(font)
        text_format.setColor(QColor("#5a1645"))
        buffer = QgsTextBufferSettings()
        buffer.setEnabled(True)
        buffer.setSize(0.8)
        buffer.setColor(QColor(255, 255, 255, 220))
        text_format.setBuffer(buffer)
        settings.setFormat(text_format)
        settings.dist = 1.2
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)
    except Exception:
        pass
    layer.triggerRepaint()


def ensure_cpt_layer(project: Optional[QgsProject], gpkg_path: str,
                     visible: bool = True) -> Optional[QgsVectorLayer]:
    """Find-or-add the project-wide CPT locations layer (Burial Planner group).

    Not part of any plan's subgroup: CPTs are shared by every plan, so plan
    switching never hides them (``set_active_plan_layers`` does not match it).
    """
    project = project or QgsProject.instance()
    existing = find_layer(project, gpkg_path, schema.CPT_LAYER_NAME)
    if existing is not None and existing.isValid():
        return existing  # the user's layer-tree visibility is left alone
    if open_gpkg_layer(gpkg_path, schema.CPT_LAYER_NAME) is None:
        return None
    layer = _ensure_layer(project, gpkg_path, schema.CPT_LAYER_NAME, apply_cpt_style,
                          expected_fields=schema.CPT_LAYER_FIELDS, reload=True)
    if layer is not None:
        node = project.layerTreeRoot().findLayer(layer.id())
        if node is not None:
            try:
                node.setItemVisibilityChecked(bool(visible))
            except (AttributeError, RuntimeError):
                pass
    return layer


def set_cpt_layer_visible(project: Optional[QgsProject], gpkg_path: str, visible: bool) -> None:
    project = project or QgsProject.instance()
    layer = find_layer(project, gpkg_path, schema.CPT_LAYER_NAME)
    if layer is None:
        if visible:
            ensure_cpt_layer(project, gpkg_path, True)
        return
    node = project.layerTreeRoot().findLayer(layer.id())
    if node is not None:
        try:
            node.setItemVisibilityChecked(bool(visible))
        except (AttributeError, RuntimeError):
            pass


# -- project sync ------------------------------------------------------------


# Overlays sit beside the route, not on it, so the burial/skip sections
# (drawn on the line) and the tool path (its own geometry) stay readable:
# ground-model ribbons to port (positive offset, seabed nearest the route,
# target depth outside it) and the BAS register to starboard.
_GROUND_OFFSETS_MM = {"seabed": "1.3", "target": "2.7"}
_BAS_OFFSET_MM = "-1.6"
_BAS_COLOR = "#b8860b"


def _data_defined_colour(symbol, field: str) -> None:
    """Stroke colour from a feature field, on every symbol layer."""
    try:
        from qgis.core import QgsProperty

        from ..qgis_compat import symbol_layer_property
        key = symbol_layer_property("StrokeColor")
        if key is None:
            return
        for i in range(symbol.symbolLayerCount()):
            symbol.symbolLayer(i).setDataDefinedProperty(
                key, QgsProperty.fromField(field))
    except Exception:
        pass


def apply_ground_style(layer) -> None:
    try:
        from qgis.core import QgsLineSymbol, QgsRuleBasedRenderer
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return
    root = QgsRuleBasedRenderer.Rule(None)
    for horizon, label in (("seabed", "Seabed soil class"),
                           ("target", "Soil class at target burial depth")):
        symbol = QgsLineSymbol.createSimple({
            "color": "#c8c8c8", "width": "1.4", "line_style": "solid",
            "offset": _GROUND_OFFSETS_MM[horizon], "offset_unit": "MM",
            "capstyle": "flat"})
        _data_defined_colour(symbol, "color")
        rule = QgsRuleBasedRenderer.Rule(symbol)
        rule.setLabel(label)
        rule.setFilterExpression("\"horizon\" = '" + horizon + "'")
        root.appendChild(rule)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    try:
        layer.setDisplayExpression(
            "concat(\"class_label\", ' (', \"horizon\", ') KP ', "
            "format_number(\"start_kp\", 3), '-', format_number(\"end_kp\", 3))")
    except Exception:
        pass
    layer.triggerRepaint()


def apply_bas_style(layer) -> None:
    try:
        from qgis.core import QgsLineSymbol, QgsRuleBasedRenderer
    except ImportError:
        return
    if layer is None or not layer.isValid():
        return
    symbol = QgsLineSymbol.createSimple({
        "color": _BAS_COLOR, "width": "1.2", "line_style": "solid",
        "offset": _BAS_OFFSET_MM, "offset_unit": "MM", "capstyle": "flat"})
    root = QgsRuleBasedRenderer.Rule(None)
    rule = QgsRuleBasedRenderer.Rule(symbol)
    rule.setLabel("BAS register row")
    root.appendChild(rule)
    layer.setRenderer(QgsRuleBasedRenderer(root))
    try:
        layer.setDisplayExpression(
            "concat('BAS KP ', format_number(\"start_kp\", 3), '-', "
            "format_number(\"end_kp\", 3))")
    except Exception:
        pass
    layer.triggerRepaint()


def burial_group(project: Optional[QgsProject] = None, create: bool = True):
    project = project or QgsProject.instance()
    root = project.layerTreeRoot()
    group = root.findGroup(BURIAL_GROUP)
    if group is None and create:
        group = root.insertGroup(0, BURIAL_GROUP)
    return group


def plan_group_name(plan: Dict) -> str:
    """Display name of a plan's layer-tree subgroup."""
    name = str(plan.get("name") or "Plan").strip() or "Plan"
    rev = str(plan.get("rev_label") or "").strip()
    return f"{name} ({rev})" if rev else name


def plan_group(project: Optional[QgsProject], plan: Dict,
               create: bool = True):
    """Find-or-create the plan's subgroup inside the Burial Planner group.

    Each plan's sections/events/hazards (and installation-path) layers live
    in their own group so a multi-plan project stays organised. Matching is
    by display name within the Burial Planner group only — an unrelated
    user group elsewhere with the same name is never touched.
    """
    parent = burial_group(project, create=create)
    if parent is None:
        return None
    try:
        from qgis.core import QgsLayerTreeGroup
    except ImportError:
        return parent
    name = plan_group_name(plan)
    for child in parent.children():
        if isinstance(child, QgsLayerTreeGroup) and child.name() == name:
            return child
    if not create:
        return None
    return parent.addGroup(name)


def _move_layer_into_group(project: QgsProject, layer, group) -> None:
    """Move an existing layer-tree node into ``group`` (no-op when already
    there). Used to migrate pre-grouping projects, where plan layers sat
    directly under the Burial Planner group: the node is cloned into the
    subgroup (visibility and expanded state survive) and the original
    removed — the map layer itself is never touched."""
    if group is None:
        return
    try:
        node = project.layerTreeRoot().findLayer(layer.id())
        if node is None or node.parent() is group:
            return
        clone = node.clone()
        group.addChildNode(clone)
        parent = node.parent()
        if parent is not None:
            parent.removeChildNode(node)
    except Exception:
        pass  # organisational only — never break a layer refresh over it


def _prune_empty_plan_group(project: QgsProject, plan: Dict) -> None:
    """Remove the plan's subgroup once its last layer is gone (rename
    retirement / plan deletion). A non-empty group — e.g. shared by a
    like-named duplicate plan — is left alone."""
    try:
        group = plan_group(project, plan, create=False)
        if group is not None and not group.children():
            parent = group.parent()
            if parent is not None:
                parent.removeChildNode(group)
    except Exception:
        pass


# Bump when any apply_*_style output changes so already-loaded layers are
# restyled exactly once (the old code rebuilt renderers + labelling and
# forced three canvas repaints on every single edit).
_STYLE_VERSION = "1"
_STYLE_VERSION_PROPERTY = "bp_style_version"


def _style_outdated(layer) -> bool:
    """The layer's style predates this version's (or carries none)."""
    try:
        return int(str(layer.customProperty(_STYLE_VERSION_PROPERTY, "") or 0)) < int(_STYLE_VERSION)
    except ValueError:
        return True

# (normalised gpkg path, layer name) -> map layer id. Avoids scanning every
# project layer three times per refresh.
_layer_id_cache: Dict[Tuple[str, str], str] = {}


def find_layer(project: QgsProject, gpkg_path: str, layer_name: str
               ) -> Optional[QgsVectorLayer]:
    if not layer_name:
        return None
    cache_key = (normalised_path(gpkg_path), layer_name)
    cached_id = _layer_id_cache.get(cache_key)
    if cached_id:
        layer = project.mapLayer(cached_id)
        if isinstance(layer, QgsVectorLayer) and layer.isValid() \
                and layer_name_from_source(layer.source(),
                                           gpkg_path) == layer_name:
            return layer
        _layer_id_cache.pop(cache_key, None)
    for layer in project.mapLayers().values():
        if isinstance(layer, QgsVectorLayer) \
                and layer_name_from_source(layer.source(), gpkg_path) == layer_name:
            _layer_id_cache[cache_key] = layer.id()
            return layer
    return None


def _ensure_layer(project: QgsProject, gpkg_path: str, layer_name: str,
                  style_fn, expected_fields=None,
                  reload: bool = True,
                  plan: Optional[Dict] = None) -> Optional[QgsVectorLayer]:
    existing = find_layer(project, gpkg_path, layer_name)
    if existing is None:
        existing = _repair_moved_layer(project, gpkg_path, layer_name,
                                       style_fn)
    if existing is not None and existing.isValid():
        if plan:
            # Pre-grouping projects keep working: a plan layer sitting flat
            # in the Burial Planner group migrates into the plan's subgroup
            # the first time the plan is ensured.
            _move_layer_into_group(project, existing,
                                   plan_group(project, plan))
        # A loaded layer caches its field map. When the tool's layer schema
        # gains a column (e.g. section_ref, skip_handling) the cached map can
        # go stale after the table is rewritten, silently breaking the
        # rule-based renderer's field lookups ("kind" no longer resolves, so
        # e.g. skip lines stop drawing). Re-point the layer at its source to
        # rebuild the field map in place — layer id, tree position and
        # project references all survive.
        wanted = {name for name, _type in (expected_fields or [])}
        have = set(existing.fields().names())
        fields_stale = bool(wanted) and not wanted.issubset(have)
        if fields_stale:
            try:
                existing.setDataSource(gpkg_layer_uri(gpkg_path, layer_name),
                                       layer_name, "ogr")
                log_info(f"Burial Planner: rebuilt the stale field map of "
                         f"plan layer '{layer_name}' (schema gained columns).")
            except Exception:
                # The layer keeps its stale field map: its style may not
                # draw every feature until the project is reopened.
                log_exception("Burial Planner: could not refresh the field "
                              f"map of plan layer '{layer_name}'")
        if reload:
            existing.dataProvider().reloadData()
            existing.updateExtents()
        # Tool-owned presentation layers: reapply the style only when the
        # styling code changed (or the field map was rebuilt), so style
        # fixes still reach layers saved in old projects without paying a
        # renderer + labelling rebuild and repaint per edit. A newer plugin
        # version's style is left alone (no restyling back and forth when
        # users of two versions share the project).
        if fields_stale or _style_outdated(existing):
            style_fn(existing)
            existing.setCustomProperty(_STYLE_VERSION_PROPERTY,
                                       _STYLE_VERSION)
        elif reload:
            existing.triggerRepaint()
        return existing
    layer = QgsVectorLayer(gpkg_layer_uri(gpkg_path, layer_name), layer_name, "ogr")
    if not layer.isValid():
        return None
    group = plan_group(project, plan) if plan else None
    # QGIS 4 makes empty layer-tree groups false; they are still valid groups.
    if group is None:
        group = burial_group(project)
    project.addMapLayer(layer, False)
    group.addLayer(layer)
    try:
        layer.setReadOnly(True)  # users edit only through the tool
    except Exception:
        pass
    style_fn(layer)
    layer.setCustomProperty(_STYLE_VERSION_PROPERTY, _STYLE_VERSION)
    _layer_id_cache[(normalised_path(gpkg_path), layer_name)] = layer.id()
    return layer


def _repair_moved_layer(project: QgsProject, gpkg_path: str, layer_name: str,
                        style_fn) -> Optional[QgsVectorLayer]:
    """Repoint a broken project layer of this table instead of adding a twin.

    A project opened from a moved folder keeps its plan layers, invalid, on
    the old path. The dock resolves its plan file while the project is
    still being read — before the plugin's ``projectRead`` repair — so
    without this every plan layer was added a second time.
    """
    for layer in project.mapLayers().values():
        if not isinstance(layer, QgsVectorLayer) or layer.isValid():
            continue
        source = layer.source()
        name = _burial_layer_name(source) or (
            schema.CPT_LAYER_NAME if _cpt_layer_source(source) else "")
        if name != layer_name:
            continue
        from ..workbench.project_layers import repair_layer

        if open_gpkg_layer(gpkg_path, layer_name) is None \
                or not repair_layer(layer, gpkg_path, layer_name):
            return None
        style_fn(layer)
        layer.setCustomProperty(_STYLE_VERSION_PROPERTY, _STYLE_VERSION)
        try:
            layer.setReadOnly(True)
        except Exception:
            pass
        _layer_id_cache[(normalised_path(gpkg_path), layer_name)] = layer.id()
        log_info(f"Burial Planner: repointed plan layer '{layer_name}' at "
                 f"{gpkg_path}")
        return layer
    return None


def project_has_store_layers(project: Optional[QgsProject],
                             gpkg_path: str) -> bool:
    """Whether any project layer reads from the plan file ``gpkg_path``."""
    project = project or QgsProject.instance()
    if not gpkg_path:
        return False
    return any(layer_name_from_source(layer.source(), gpkg_path)
               for layer in project.mapLayers().values())


def ensure_plan_layers(project: Optional[QgsProject], gpkg_path: str, plan: Dict,
                       parts: Optional[Sequence[str]] = None,
                       bas_fields=None
                       ) -> Tuple[Optional[QgsVectorLayer], Optional[QgsVectorLayer]]:
    """Find-or-add the plan's sections + events layers (sections beneath).

    ``parts`` limits provider reloads/repaints to the layers whose tables
    were just rewritten; the others are only ensured present.
    """
    project = project or QgsProject.instance()
    wanted = set(parts) if parts is not None else set(ALL_PLAN_LAYER_PARTS)
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    sections = _ensure_layer(project, gpkg_path,
                             schema.sections_layer_name(*base_args),
                             apply_sections_style,
                             expected_fields=schema.SECTIONS_LAYER_FIELDS,
                             reload="sections" in wanted, plan=plan)
    events = _ensure_layer(project, gpkg_path,
                           schema.events_layer_name(*base_args),
                           apply_events_style,
                           expected_fields=schema.EVENTS_LAYER_FIELDS,
                           reload="events" in wanted, plan=plan)
    scale = RiskScale.from_plan(plan)
    hazards = _ensure_layer(project, gpkg_path,
                            schema.hazards_layer_name(*base_args),
                            lambda layer: apply_hazards_style(layer, scale),
                            expected_fields=schema.HAZARDS_LAYER_FIELDS,
                            reload="hazards" in wanted, plan=plan)
    if hazards is not None and hazards.customProperty(_RISK_SCALE_PROPERTY, "") != json.dumps(scale.rows()):
        apply_hazards_style(hazards, scale)
        hazards.triggerRepaint()
    _ensure_layer(project, gpkg_path,
                  schema.ground_layer_name(*base_args),
                  apply_ground_style,
                  expected_fields=schema.GROUND_LAYER_FIELDS,
                  reload="ground" in wanted, plan=plan)
    _ensure_layer(project, gpkg_path,
                  schema.bas_layer_name(*base_args),
                  apply_bas_style,
                  expected_fields=bas_fields or schema.BAS_LAYER_BASE_FIELDS,
                  reload="bas" in wanted, plan=plan)
    return sections, events


def set_plan_layer_visibility(project: Optional[QgsProject], gpkg_path: str,
                              plan: Dict, name_fn, visible: bool) -> None:
    """Check/uncheck one of the plan's layers in the layer tree (tab toggles)."""
    project = project or QgsProject.instance()
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    layer = find_layer(project, gpkg_path, name_fn(*base_args))
    if layer is None:
        return
    node = project.layerTreeRoot().findLayer(layer.id())
    if node is not None:
        try:
            node.setItemVisibilityChecked(bool(visible))
        except (AttributeError, RuntimeError):
            pass


def plan_layer_exists(project: Optional[QgsProject], gpkg_path: str,
                      plan: Dict, name_fn) -> bool:
    project = project or QgsProject.instance()
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    return find_layer(project, gpkg_path, name_fn(*base_args)) is not None


def set_active_plan_layers(project: Optional[QgsProject], plan: Dict) -> None:
    """Make the selected plan the visible one in the Burial Planner group.

    Layer visibility follows the dock's plan selector: the active plan's
    sections/events/hazards nodes are checked and every other plan's burial
    layers are unchecked — never removed, so nothing is lost by switching
    back and forth (and a comparison overlay can still be re-checked by
    hand until the next plan switch).
    """
    project = project or QgsProject.instance()
    group = burial_group(project, create=False)
    if group is None:
        return
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    active = {schema.sections_layer_name(*base_args),
              schema.events_layer_name(*base_args),
              schema.hazards_layer_name(*base_args),
              schema.tool_path_layer_name(*base_args),
              schema.barge_track_layer_name(*base_args),
              schema.path_issues_layer_name(*base_args),
              schema.ground_layer_name(*base_args),
              schema.bas_layer_name(*base_args)}
    for node in group.findLayers():  # recursive: plan subgroups included
        layer = node.layer()
        if layer is None:
            continue
        name = _burial_layer_name(layer.source())
        if not name:
            continue
        try:
            node.setItemVisibilityChecked(name in active)
        except (AttributeError, RuntimeError):
            pass
    # The active plan's subgroup itself must be checked, or its freshly
    # checked layers stay invisible behind an unchecked parent.
    sub = plan_group(project, plan, create=False)
    if sub is not None:
        try:
            sub.setItemVisibilityChecked(True)
        except (AttributeError, RuntimeError):
            pass


def remove_plan_layers(project: Optional[QgsProject], gpkg_path: str, plan: Dict) -> None:
    project = project or QgsProject.instance()
    base_args = (plan.get("name") or "plan", plan.get("rev_label") or "",
                 plan.get("plan_id") or "")
    for name in (schema.sections_layer_name(*base_args),
                 schema.events_layer_name(*base_args),
                 schema.hazards_layer_name(*base_args),
                 schema.tool_path_layer_name(*base_args),
                 schema.barge_track_layer_name(*base_args),
                 schema.path_issues_layer_name(*base_args),
                 schema.ground_layer_name(*base_args),
                 schema.bas_layer_name(*base_args)):
        layer = find_layer(project, gpkg_path, name)
        if layer is not None:
            project.removeMapLayer(layer.id())
    _prune_empty_plan_group(project, plan)


# -- project-open self-healing ----------------------------------------------


def working_copy_layers(project, path):
    """Loaded plan tables and outputs in this file, excluding external input layers."""
    result = []
    for layer in project.mapLayers().values():
        if layer.providerType() != "ogr":
            continue
        source = layer.source()
        table = layer_name_from_source(source, path)
        if table and (table in schema.REGISTRY_TABLES or table == schema.CPT_LAYER_NAME or _burial_layer_name(source)):
            result.append(layer)
    return result


def follow_working_copy(layers, new_path):
    """Keep layer IDs, styles and source options. Restore the original sources if a switch fails."""
    changed = []
    try:
        for layer in layers:
            source = layer.source()
            style = QgsMapLayerStyle()
            style.readFromLayer(layer)
            changed.append((layer, source, style))
            uri = new_path + "|" + source.split("|", 1)[1]
            layer.setDataSource(uri, layer.name(), "ogr")
            if not layer.isValid() or not layer_name_from_source(layer.source(), new_path):
                raise ValueError(f"Could not connect {layer.name()} to the working copy.")
            style.writeToLayer(layer)
    except Exception:
        for layer, source, style in reversed(changed):
            layer.setDataSource(source, layer.name(), "ogr")
            style.writeToLayer(layer)
        raise


def _burial_layer_name(source: str) -> str:
    """The gpkg layer name when ``source`` looks like a burial plan layer."""
    for part in str(source or "").split("|")[1:]:
        key, sep, value = part.partition("=")
        if sep and key.lower() == "layername" and value.startswith("bp_") \
                and (value.endswith("_sections") or value.endswith("_events")
                     or value.endswith("_hazards")
                     or value.endswith("_tool_path")
                     or value.endswith("_barge_track")
                     or value.endswith("_path_issues")
                     or value.endswith("_ground")
                     or value.endswith("_bas")):
            return value
    return ""


def _cpt_layer_source(source: str) -> bool:
    """Whether ``source`` names the CPT locations table of a GeoPackage."""
    return any(part.partition("=")[0].lower() == "layername"
               and part.partition("=")[2] == schema.CPT_LAYER_NAME
               for part in str(source or "").split("|")[1:])


def discover_gpkg_path(project: Optional[QgsProject] = None) -> Optional[str]:
    """Find the project's burial-plans GeoPackage without creating one.

    Mirrors the Workbench recovery order: the saved project entry, the same
    basename beside a relocated project file, then the conventional default
    path. Returns None when no valid registry is found.
    """
    from .store import (
        BurialStore,
        default_project_gpkg_path,
        project_gpkg_path,
    )

    project = project or QgsProject.instance()

    def is_store(path: Optional[str]) -> bool:
        if not path:
            return False
        try:
            return BurialStore(path).exists()
        except Exception:
            log_exception(f"Burial Planner: plan file not readable: {path}",
                          level=logging.DEBUG)
            return False

    saved = project_gpkg_path(project)
    if is_store(saved):
        return saved
    if saved:
        return None
    fallback = default_project_gpkg_path(project)
    if is_store(fallback):
        return fallback
    return None


def restore_burial_layers(project: Optional[QgsProject] = None) -> int:
    """Repair broken burial plan layers after a project opens. Never raises.

    Runs on ``projectRead`` without requiring the dock: any ``bp_*``
    sections/events layer whose source no longer resolves (moved GeoPackage,
    stale relative path, ...) is pointed back at the project's discovered
    burial-plans GeoPackage and re-styled. Repair only — plan layers are
    added when a plan is opened in the dock, never here.
    Returns the number of layers repaired.
    """
    try:
        project = project or QgsProject.instance()
        broken = [layer for layer in project.mapLayers().values()
                  if isinstance(layer, QgsVectorLayer) and not layer.isValid()
                  and (_burial_layer_name(layer.source())
                       or _cpt_layer_source(layer.source()))]
        if not broken:
            return 0
        gpkg_path = discover_gpkg_path(project)
        if not gpkg_path:
            return 0
        from ..workbench.project_layers import repair_layer

        from ..project_storage import repair_project_layers, stored_project_path
        touched = repair_project_layers(project, stored_project_path(project, "burial_gpkg"), gpkg_path)
        for layer in broken:
            if layer.isValid():
                continue
            name = _burial_layer_name(layer.source()) or schema.CPT_LAYER_NAME
            if open_gpkg_layer(gpkg_path, name) is None:
                continue
            if repair_layer(layer, gpkg_path, name):
                if name.endswith("_sections"):
                    style_fn = apply_sections_style
                elif name.endswith("_hazards"):
                    style_fn = apply_hazards_style
                elif name.endswith("_tool_path"):
                    from .path_layers import apply_tool_path_style
                    style_fn = apply_tool_path_style
                elif name.endswith("_barge_track"):
                    from .path_layers import apply_barge_track_style
                    style_fn = apply_barge_track_style
                elif name.endswith("_path_issues"):
                    from .path_layers import apply_path_issues_style
                    style_fn = apply_path_issues_style
                elif name.endswith("_ground"):
                    style_fn = apply_ground_style
                elif name.endswith("_bas"):
                    style_fn = apply_bas_style
                elif name == schema.CPT_LAYER_NAME:
                    style_fn = apply_cpt_style
                else:
                    style_fn = apply_events_style
                style_fn(layer)
                try:
                    layer.setReadOnly(True)
                except Exception:
                    pass
                touched += 1
        return touched
    except Exception:
        log_exception("Burial Planner: repairing plan layers failed")
        return 0
