"""Fixed plough endpoints, disconnected tracks and shared-plan edits."""
import json
import math
from types import SimpleNamespace
from unittest.mock import patch

from qgis.core import QgsCoordinateReferenceSystem, QgsGeometry, QgsPointXY, QgsProject

from ..burial import path_data, schema
from ..burial.report import build_report_html
from ..burial.path_task import InstallationPathTask, build_path_work
from ..burial.tabs import paths_tab
from ..kp_geo_utils import RouteFrame
from ..kp_range_utils import make_kp_distance_area
from .test_burial_dock_lifecycle import _Harness
from .test_burial_path_task import _route
from .test_burial_tools import _tool

REQUIRES_QGIS = True


def _section(a, b, kind=schema.SECTION_BURIAL, method=""):
    return {"start_kp": a, "end_kp": b, "kind": kind, "method": method,
            "start_event_id": f"start-{a}", "end_event_id": f"end-{b}"}


def test_coverage_uses_real_pairs_and_leaves_the_whole_scope_fingerprint_intact():
    ranges = [_section(2, 3), _section(0, 1), _section(1, 2, schema.SECTION_SKIP),
              _section(3, 4, method=schema.METHOD_TRENCHER), _section(4, 5, schema.SECTION_INSUFFICIENT)]
    def limits(rows, direction=1):
        return path_data.planned_plough_limits(rows, schema.METHOD_PLOUGH, direction)

    saved = limits(ranges)
    assert saved.runs == ((0, 1), (2, 3))
    assert limits(ranges, -1).runs == ((3, 2), (1, 0))
    assert limits([_section(0, 1), _section(1, 2)]).runs == ((0, 1), (1, 2))
    assert saved == limits([dict(row, notes="edited") for row in reversed(ranges)])
    assert limits(ranges + [_section(0.5, 0.75, schema.SECTION_SKIP)]).issue
    assert limits([dict(ranges[0], end_event_id="")]).issue
    assert limits([_section(0, 0)]).issue
    assert limits([_section(0, 2, schema.SECTION_SKIP)]).issue
    plan = {"direction": 1, "scope_start_kp": 0, "scope_end_kp": 5}
    full = path_data.build_fingerprints(plan, "route", None, None, {})
    assert full == path_data.build_fingerprints(plan, "route", None, None,
                                                path_data.DEFAULT_CONFIG, plough_limits=saved)
    config = {"plough_sections_only": True}
    scoped = path_data.build_fingerprints(plan, "route", None, None, config, plough_limits=saved)
    moved = path_data.build_fingerprints(plan, "route", None, None, config,
                                         plough_limits=limits([_section(0, 1.1), _section(2, 3)]))
    assert full["tool"] != scoped["tool"] != moved["tool"]
    assert full["barge"] != scoped["barge"] != moved["barge"]


def test_solve_both_approaches_before_a_lift_near_a_turn():
    route, distance, points = _route()
    route = RouteFrame.from_source(route.geometries, distance, start_kp_km=7.0)
    corner1 = route.kp_at_point(points[1]).kp_km
    corner2 = route.kp_at_point(points[2]).kp_km
    runs = [_section(7.015, corner1 + 0.007), _section(corner2 - 0.007, route.end_kp_km - 0.015)]
    gap = 0.5 * (corner1 + corner2)
    for direction in (1, -1):
        plan = {"plan_id": "paths", "direction": direction,
                "scope_start_kp": route.start_kp_km, "scope_end_kp": route.end_kp_km}
        limits = path_data.planned_plough_limits(runs, "plough", direction)
        for mode in (path_data.MODE_FILLET, path_data.MODE_THROUGH):
            config = dict(path_data.DEFAULT_CONFIG, plough_sections_only=True, mode=mode,
                          adjustments=[(gap, 8.0), (corner1 + 0.007, 5.0)])
            work = build_path_work(route, distance, plan, 20.0, mode, 0.0, "Plough", "plough",
                                   {}, config, plough_limits=limits,
                                   layback_profile={"points_json": "[[0, 12.5]]"})
            task = InstallationPathTask(work, lambda _: None)
            assert task.run(), task.error
            result = task.result
            summary = result.summary
            assert len(result.tool_parts) == len(result.barge_parts) == len(limits.runs) == 2
            assert summary["omitted_adjustments"] == 2 and summary["adjustment_count"] == 0
            assert summary["course_change_count"] == 2
            assert [d["control_no"] for d in result.diagnostics] == [1, 2]
            assert math.isclose(summary["route_length_m"], sum(abs(b - a) * 1000 for a, b in limits.runs),
                                abs_tol=0.002)
            for (down, up), track, tow, run in zip(limits.runs, result.tool_parts,
                                                    result.barge_parts, summary["plough_runs"]):
                assert len(track) == len(tow) and len(track) > 2
                low, high = sorted((down, up))
                stations = [route.kp_at_point(QgsPointXY(*p)).kp_km for p in track]
                assert min(stations) >= low - 1e-6 and max(stations) <= high + 1e-6
                for index, kp in ((0, down), (-1, up)):
                    end = QgsPointXY(*track[index])
                    assert distance.measureLine(end, route.point_at_kp(kp)) < 0.001
                    assert abs(distance.measureLine(end, QgsPointXY(*tow[index])) - 12.5) < 0.002
                # Arrival heading follows the final course despite the tight corner.
                heading = distance.bearing(QgsPointXY(*track[-2]), QgsPointXY(*track[-1]))
                expected = distance.bearing(route.point_at_kp(up - direction * 0.001), route.point_at_kp(up))
                error = math.atan2(math.sin(heading - expected), math.cos(heading - expected))
                assert abs(math.degrees(error)) < 10.0
                assert (run["pldn_kp"], run["plup_kp"]) == (down, up)
                assert all(abs(kp - gap) > 0.01 for kp in run["dcc"]["kp"])
            row = result.registry_row(work)
            for key in ("tool_path_wkt", "barge_track_wkt"):
                geometry = QgsGeometry.fromWkt(row[key])
                assert geometry.isMultipart() and len(geometry.asMultiPolyline()) == 2
    # At a PLUP only seven metres beyond the first turn, the 20 m whole-route
    # fillet still cuts the corner. Simply masking that result would miss PLUP.
    plan["direction"] = 1
    work = build_path_work(route, distance, plan, 20, "fillet", 0, "Plough", "plough", {}, {})
    task = InstallationPathTask(work, lambda _: None)
    assert task.run(), task.error
    line = QgsGeometry.fromPolylineXY([QgsPointXY(*p) for p in task.result.tool_wgs84])
    lift = route.point_at_kp(corner1 + 0.007)
    assert distance.measureLine(lift, line.nearestPoint(QgsGeometry.fromPointXY(lift)).asPoint()) > 1.0


def test_infeasible_or_missing_plough_limits_never_produce_a_partial_or_whole_path():
    route, distance, points = _route()
    corner = route.kp_at_point(points[1]).kp_km
    plan = {"direction": 1, "scope_end_kp": route.end_kp_km}
    config = {"plough_sections_only": True}
    args = (route, distance, plan, 100, "fillet", 0, "Plough", "plough", {}, config)
    bad = path_data.planned_plough_limits([_section(0.0, 0.02),
                                           _section(corner - 0.004, corner + 0.007)], "plough", 1)
    task = InstallationPathTask(build_path_work(*args, plough_limits=bad), lambda _: None)
    assert not task.run() and task.result is None and "PLUP" in task.error
    no_runs = path_data.planned_plough_limits([_section(0, 0.2, schema.SECTION_SKIP)], "plough", 1)
    for limits in (no_runs, None):
        try:
            build_path_work(*args, plough_limits=limits)
        except ValueError as exc:
            assert "PLUP" in str(exc)
        else:
            raise AssertionError("Missing limits became a whole-scope job")


def test_single_reverse_grid_run_keeps_its_chainage_and_interior_adjustment():
    base, _, _ = _route()
    grid = make_kp_distance_area(QgsCoordinateReferenceSystem("EPSG:4326"),
                                 QgsProject.instance().transformContext(),
                                 mode="cartesian", grid_crs="EPSG:32630")
    route = RouteFrame.from_source(base.geometries, grid, start_kp_km=12.0)
    plan = {"direction": -1, "scope_start_kp": 12, "scope_end_kp": route.end_kp_km}
    limits = path_data.planned_plough_limits([_section(12.01, 12.10)], "plough", -1)
    config = {"plough_sections_only": True, "adjustments": [(12.05, 3)]}
    work = build_path_work(route, grid, plan, 8, "fillet", 0, "Plough", "plough",
                           {}, config, plough_limits=limits)
    task = InstallationPathTask(work, lambda _: None)
    assert task.run(), task.error
    track = task.result.tool_wgs84
    for i, kp in ((0, 12.1), (-1, 12.01)):
        assert grid.measureLine(QgsPointXY(*track[i]), route.point_at_kp(kp)) < 0.001
    summary = task.result.summary
    assert summary["adjustment_count"] == 1 and summary["omitted_adjustments"] == 0
    assert summary["dcc_max_abs_m"] >= 2.99
    assert task.result.registry_row(work)["tool_path_wkt"].startswith("LINESTRING")


def test_builder_edits_flag_paths_without_overwriting_a_saved_or_running_result():
    with _Harness() as h:
        dock = h.dock
        model, tab = dock.model, dock.paths_tab
        model.route, model.distance, _ = _route()
        assert model.save_tool(_tool(configs=[{"config_id": "c1", "min_turn_radius_m": 20.0}]))
        assert model.update_plan({"scope_start_kp": 0.0, "scope_end_kp": model.route.end_kp_km})
        assert model.update_gen_params({"tool_id": "t1", "tool_config_id": "c1"})
        assert model.save_layback_profile({"layback_id": "tow", "name": "Constant",
                                          "points_json": json.dumps([[0, 12.5]]), "outside_mode": "error"})
        events = [(0.02, schema.EVENT_BURIAL_START), (0.10, schema.EVENT_BURIAL_END),
                  (0.20, schema.EVENT_BURIAL_START), (0.35, schema.EVENT_BURIAL_END)]
        ids = [model.add_event(kp, kind) for kp, kind in events]
        assert all(ids)
        assert not tab.plough_sections_check.isChecked()
        tab.plough_sections_check.setChecked(True)
        tab.generate_barge_check.setChecked(True)
        tab.layback_combo.setCurrentIndex(tab.layback_combo.findData("tow"))
        jobs = []
        manager = SimpleNamespace(addTask=jobs.append)
        with patch.object(paths_tab.QgsApplication, "taskManager", return_value=manager):
            tab._generate()
            job = jobs.pop()
            assert job.run(), job.error
            job.finished(True)
            saved = model.path_result
            assert saved and model.path_state()["tool"] == "current", tab.status_label.text()
            assert tab._dcc_at(0.15) is None and tab._dcc_at(0.05) is not None
            assert any(math.isnan(x) for x in tab._dcc_curve.getData()[0])
            assert dock._path_display_points(0.15) == ([], [])
            with patch.object(dock.footprint_toggle, "isChecked", return_value=True), \
                    patch.object(dock, "_hide_footprint") as hide, patch.object(dock, "_draw_outlines") as draw:
                dock._update_footprint(0.15)
                hide.assert_called_once()
                draw.assert_not_called()
            first, _ = dock._path_display_points(0.06)
            second, _ = dock._path_display_points(0.23)
            for kp, points in ((0.05, first), (0.21, second)):
                anchor = model.route.point_at_kp(kp)
                snap = dock._snap_to_tool_path(anchor, points)
                assert snap is not None
                assert model.distance.measureLine(anchor, dock._segment_pose(points, *snap)[0]) < 0.05
            args = (model.plan["name"], model.plan["rev_label"], model.plan_id)
            def cached_paths(layer_name=schema.tool_path_layer_name):
                layer = model.store.open_layer(layer_name(*args))
                return [(f["status"], f["length_m"]) for f in layer.getFeatures()]
            rows = cached_paths()
            assert len(rows) == 2 and all(status == "current" for status, _ in rows)
            assert math.isclose(sum(length for _, length in rows), job.result.summary["length_m"],
                                abs_tol=0.001)
            tow = cached_paths(schema.barge_track_layer_name)
            assert len(tow) == 2 and all(status == "current" for status, _ in tow)
            assert math.isclose(sum(length for _, length in tow), job.result.summary["barge_length_m"],
                                abs_tol=0.001)
            section = next(s for s in model.sections if s["kind"] == schema.SECTION_BURIAL)
            assert model.update_section(section["section_id"], {"notes": "Review complete"})
            assert model.path_state()["tool"] == "current" and not tab.rerun_message
            assert model.insert_opposite_section(section["section_id"], 0.04, 0.06, "Planned transit")
            assert model.path_state()["tool"] == "stale" and len(model.path_plough_limits().runs) == 3
            assert model.undo_last_builder_edit()
            assert model.path_state()["tool"] == "current"
            tab._generate()
            running = jobs.pop()
            assert model.move_event(ids[1], 0.105)
            assert model.path_state()["tool"] == "stale" and "PLUP" in tab.rerun_message
            assert "PLUP" in dock.tabs.tabToolTip(dock.tabs.indexOf(tab))
            assert all(status == "stale" for status, _ in cached_paths())
            assert all(status == "stale" for status, _ in cached_paths(schema.barge_track_layer_name))
            assert running.run(), running.error
            running.finished(True)
            assert "changed during generation" in tab.status_label.text()
            assert model.store.get_path_result(model.plan_id) == saved
            assert model.move_event(ids[1], 0.10)
            assert model.path_state()["tool"] == "current" and not tab.rerun_message
            report = build_report_html(model.plan, model.sections, model.events, [], [],
                                       path_result=saved, path_state=model.path_state())
            assert "KP 0.020 to 0.100, KP 0.200 to 0.350" in report
            assert "Vessel transit is omitted" in report
            tab._generate()
            external = jobs.pop()
            assert external.run(), external.error
            # A second editor moved a deployment without refreshing this dock.
            rows = model.store.list_sections(model.plan_id)
            plough = next(s for s in rows if s["kind"] == schema.SECTION_BURIAL)
            plough["start_kp"] += 0.005
            model.store.save_sections(model.plan_id, rows)
            external.finished(True)
            assert model.store.get_path_result(model.plan_id) == saved
            assert "could not be saved" in tab.status_label.text()
            assert model.load_plan(model.plan_id)
            assert "PLUP" in tab.rerun_message and model.path_state()["tool"] == "stale"
            assert model.path_result == saved
            assert all(status == "stale" for status, _ in cached_paths())
