"""Real GeoPackage edits, Plan Builder selection, BAS previews and file exports."""
import codecs
from contextlib import closing
import csv
import io
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from qgis.PyQt.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox
from qgis.core import QgsProject, QgsVectorLayer

from ..burial import bas_model, change_log, generation, report, schema, section_notes, store as store_module
from ..burial.profile_data import PlanProfile
from ..burial.profile_guides_ui import ProfileGuidesDialog
from ..burial.tabs.tools_tab import ToolDialog, _CONFIG_KEYS
from ..qgis_compat import MESSAGE_BOX_YES
from ..schema_guard import NewerVersionError
from .temp_utils import temporary_directory
from .test_burial_dock_lifecycle import _Harness
from .test_burial_multitool import _seed
from .test_burial_plan_import_wizard import _model

REQUIRES_QGIS = True


class BuilderGuideTests(unittest.TestCase):
    def test_v13_handoff_and_independent_checked_copy(self):
        with temporary_directory() as folder:
            model = _model(folder)
            _seed(model)
            store = model.store
            plan_id = model.plan_id
            section = next(s for s in model.sections if s["kind"] == "burial")
            self.assertTrue(model.update_section(section["section_id"], {"notes": "survey log №4"}))
            rows = store.list_sections(plan_id)
            store.write_meta("min_compatible_version", "13")
            store.migrate()
            self.assertEqual(store.read_meta()["schema_version"], "13")
            self.assertFalse(store.supports_extended_fields())
            self.assertFalse(any(Path(folder).glob("*.bak*.gpkg")))
            path = str(Path(folder) / "team_with_notes.gpkg")
            copied = store.create_working_copy(path)
            self.addCleanup(copied.close)
            self.addCleanup(store.close)
            self.assertTrue(copied.supports_extended_fields())
            self.assertEqual(copied.read_meta()["schema_version"], "14")
            self.assertFalse(copied.read_meta().get("min_compatible_version"))
            with self.assertRaises(FileExistsError):
                store.create_working_copy(path)
            orphan = Path(folder) / "older.gpkg-wal"
            orphan.write_bytes(b"previous work")
            with self.assertRaises(FileExistsError):
                store.create_working_copy(str(Path(folder) / "older.gpkg"))
            self.assertEqual(orphan.read_bytes(), b"previous work")
            self.assertFalse((Path(folder) / "older.gpkg").exists())
            racing = Path(folder) / "reserved.gpkg"
            snapshot = store_module.checked_snapshot
            def reserve_while_copying(*args, **kwargs):
                self.assertFalse(racing.exists())
                result = snapshot(*args, **kwargs)
                racing.write_bytes(b"Another user's file")
                return result
            with patch.object(store_module, "checked_snapshot", side_effect=reserve_while_copying):
                with self.assertRaises(FileExistsError):
                    store.create_working_copy(str(racing))
            self.assertEqual(racing.read_bytes(), b"Another user's file")
            self.assertEqual([{k: v for k, v in r.items() if k != "user_notes_json"} for r in copied.list_sections(plan_id)], rows)
            self.assertEqual(copied.list_change_log(plan_id), store.list_change_log(plan_id))
            enhanced = dict(section, user_notes_json='{"Survey":"Independent"}')
            with self.assertRaisesRegex(ValueError, "working copy"):
                store.upsert_rows(schema.TABLE_SECTION, [enhanced])
            copied.upsert_rows(schema.TABLE_SECTION, [enhanced])
            store.save_sections(plan_id, rows)
            self.assertEqual(section_notes.values(next(r for r in copied.list_sections(plan_id) if r["kind"] == "burial")),
                             {"Survey": "Independent"})
            with closing(sqlite3.connect(store.gpkg_path)) as original:
                self.assertNotIn("user_notes_json", [r[1] for r in original.execute("PRAGMA table_info(bp_section)")])
                self.assertEqual(original.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                conn.execute("UPDATE bp_meta SET value='15' WHERE key='schema_version'")
                conn.commit()
            with self.assertRaises(NewerVersionError):
                copied.save_sections(plan_id, [])
            self.assertEqual(len(copied.list_sections(plan_id)), len(rows))

    def test_unsaved_or_cancelled_upgrade_and_map_layers(self):
        with temporary_directory() as folder, _Harness() as h:
            dock = h.dock
            source = dock.store
            dock._show_file_format()
            self.assertIn("schema 13", dock.file_format_action.text())
            path = str(Path(folder) / "working.gpkg")
            source._write_table_rows("survey_input", [("memo", "str")], [{"memo": "survey"}])
            project = QgsProject.instance()
            plan_layer, survey = [QgsVectorLayer(source.gpkg_path + "|layername=" + name, name, "ogr")
                                  for name in (schema.TABLE_PLAN, "survey_input")]
            for layer in (plan_layer, survey):
                self.assertTrue(layer.isValid())
                project.addMapLayer(layer)
            try:
                pid = dock.model.plan_id
                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                    self.assertFalse(dock.ensure_extended_file("Named notes"))
                self.assertIs(dock.store, source)
                self.assertFalse(Path(path).exists())
                with patch.object(QMessageBox, "question", return_value=MESSAGE_BOX_YES), \
                        patch.object(QFileDialog, "getSaveFileName", return_value=(path, "")):
                    self.assertTrue(plan_layer.startEditing())
                    self.assertFalse(dock.ensure_extended_file("Named notes"))
                    self.assertFalse(Path(path).exists())
                    plan_layer.rollBack()
                    self.assertTrue(dock.ensure_extended_file("Named notes"))
                self.assertEqual(dock.model.plan_id, pid)
                dock._show_file_format()
                self.assertIn("schema 14", dock.file_format_action.text())
                self.assertEqual(plan_layer.source().split("|")[0].replace("\\", "/"), path.replace("\\", "/"))
                self.assertEqual(survey.source().split("|")[0].replace("\\", "/"), source.gpkg_path.replace("\\", "/"))
                self.assertEqual(project.mapLayer(plan_layer.id()), plan_layer)
            finally:
                project.removeMapLayers([plan_layer.id(), survey.id()])

    def test_shared_headers_merge_independent_edits_and_refuse_stale_edits(self):
        with temporary_directory() as folder:
            model = _model(folder)
            self.addCleanup(model.store.close)
            other = dict(model.store.get_plan(model.plan_id), description="Other editor")
            model.store.save_plan(other)
            self.assertTrue(model.update_plan({"notes": "Review A"}))
            self.assertEqual(model.plan["description"], "Other editor")
            model.store.save_plan(dict(model.plan, notes="Other note"))
            self.assertFalse(model.update_plan({"notes": "My stale note"}))
            self.assertEqual(model.store.get_plan(model.plan_id)["notes"], "Other note")
            self.assertFalse(model.save_tool({"tool_id": "old_shared", "configs_json": '[{"max_upslope_deg":0}]'}))
            self.assertIsNone(model.store.get_tool("old_shared"))
            model.load_plan(model.plan_id)
            _seed(model)
            saved_sections = model.store.list_sections(model.plan_id)
            old_header = model.store.get_plan(model.plan_id)
            model.store.save_plan(dict(old_header, scope_end_kp=15))
            self.assertFalse(model.move_event(model.events[0]["event_id"], 1.2, "old scope"))
            self.assertFalse(model.apply_generation(generation.GenerationOutput(), model.gen_params(), [], {}, schema.new_id()))
            self.assertEqual(model.store.list_sections(model.plan_id), saved_sections)
            self.assertEqual(model.store.get_plan(model.plan_id)["scope_end_kp"], 15)

    def test_older_file_open_migrates_a_separate_copy(self):
        with temporary_directory() as folder, _Harness() as h:
            source = _model(folder)
            _seed(source)
            source.store.write_meta("schema_version", "12")
            src = source.store.gpkg_path
            source.store.close()
            before = Path(src).read_bytes()
            dock = h.dock
            with self.assertRaisesRegex(ValueError, "schema 12"):
                dock._open_existing_store(src)
            self.assertEqual(Path(src).read_bytes(), before)
            dest = str(Path(folder) / "shared.gpkg")
            with patch.object(QFileDialog, "getOpenFileName", return_value=(src, "")), \
                    patch.object(QMessageBox, "question", return_value=MESSAGE_BOX_YES), \
                    patch.object(QFileDialog, "getSaveFileName", return_value=(dest, "")):
                dock._pick_gpkg()
            self.assertEqual(dock.store.gpkg_path, dest)
            self.assertEqual(dock.store.file_version(), 13)
            self.assertEqual(dock.store.list_sections(source.plan_id), source.sections)
            self.assertEqual(Path(src).read_bytes(), before)

    def test_cancel_copy_keeps_tool_dialog_edits(self):
        with _Harness() as h:
            model, tab = h.dock.model, h.dock.tools_tab
            original = {"tool_id": "t1", "name": "Tool", "configs_json": '[{"config_id":"x","label":"A","extra":7}]'}
            model.save_tool(original)
            saved = model.store.get_tool("t1")
            dialog = ToolDialog(saved, parent=tab, save=lambda row: tab._save_tools([row], {"t1": saved}))
            dialog.name_edit.setText("Edited tool")
            limit = dialog.configs_table.item(0, _CONFIG_KEYS.index("max_upslope_deg"))
            limit.setText("8")
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dialog._accept()
            self.assertEqual(int(dialog.result()), 0)
            self.assertEqual(limit.text(), "8")
            self.assertEqual(model.store.get_tool("t1"), saved)
            limit.setText("")
            dialog._accept()
            self.assertEqual(int(dialog.result()), 1)
            result = model.store.get_tool("t1")
            self.assertEqual(result["name"], "Edited tool")
            self.assertEqual(json.loads(result["configs_json"])[0]["extra"], 7)

    def test_note_provenance_and_stale_edit(self):
        with temporary_directory() as folder:
            model = _model(folder)
            shared = model.store
            model.store = shared.create_working_copy(str(Path(folder) / "extended.gpkg"))
            shared.close()
            self.addCleanup(model.store.close)
            _seed(model)
            parent = next(s for s in model.sections if s["kind"] == "burial")
            self.assertTrue(model.update_gen_params({"section_note_columns": ["Survey"]}, stale=False))
            self.assertTrue(model.update_section(parent["section_id"], {"notes": "Check A; B",
                                       "user_notes_json": json.dumps({"Survey": "Original <α>"})}))
            self.assertTrue(model.insert_opposite_section(parent["section_id"], 2, 4, "crossing"))
            left, skip, right = [s for s in model.sections if s["start_kp"] >= 1 and s["end_kp"] <= 6]
            self.assertFalse(section_notes.values(skip))
            for row in (left, skip, right):
                self.assertIn("crossing", row["notes"])
            self.assertEqual(section_notes.values(left), section_notes.values(right))
            self.assertTrue(model.update_section(skip["section_id"], {"user_notes_json": '{"Survey":"bridge"}'}))
            self.assertTrue(model.update_section(right["section_id"], {"user_notes_json": '{"Survey":"revision"}'}))
            self.assertTrue(model.delete_section(skip["section_id"], "new survey"))
            merged = next(s for s in model.sections if s["kind"] == "burial")
            self.assertEqual(section_notes.values(merged)["Survey"], [
                ["KP 1.000 to 2.000", "Original <α>"], ["KP 2.000 to 4.000", "bridge"],
                ["KP 4.000 to 6.000", "revision"]])
            self.assertEqual(merged["notes"].count("Check A; B"), 1)
            self.assertEqual(merged["notes"].count("crossing"), 1)
            logs = model.store.list_change_log(model.plan_id)
            self.assertIn("Removed skip", change_log.builder_details(logs[-1], merged))
            self.assertIn("bridge", change_log.builder_details(logs[-1], merged))
            for query in ("KP 3", "KP 4 to 2"):
                self.assertIn("Removed skip", change_log.range_history(logs, change_log.history_query(query))[0][1])
            self.assertIn("Original &lt;α&gt;", report.build_report_html(model.plan, model.sections, model.events, [], []))
            twin = model.store.duplicate_plan(model.plan_id, "Duplicate")
            copied = next(s for s in model.store.list_sections(twin) if s["kind"] == "burial")
            self.assertEqual(section_notes.values(copied), section_notes.values(merged))
            self.assertIsNotNone(model.undo_last_builder_edit())
            restored = next(s for s in model.sections if s["section_id"] == skip["section_id"])
            self.assertEqual(section_notes.values(restored), {"Survey": "bridge"})
            history = change_log.range_history(model.store.list_change_log(model.plan_id), restored)
            self.assertIn("Rolled back #", history[0][1])
            changed = dict(restored, notes="Someone else's edit")
            model.store.upsert_rows(schema.TABLE_SECTION, [changed])
            self.assertFalse(model.update_section(skip["section_id"], {"notes": "stale"}))
            self.assertFalse(model.delete_section(skip["section_id"]))
            self.assertEqual(next(s["notes"] for s in model.store.list_sections(model.plan_id)
                                  if s["section_id"] == skip["section_id"]), "Someone else's edit")

    def test_reverse_table_edit_and_csv(self):
        with temporary_directory() as folder, _Harness() as h:
            dock = h.dock
            model, builder = dock.model, dock.builder_tab
            self.assertTrue(model.update_plan({"direction": -1, "scope_start_kp": 0, "scope_end_kp": 7}))
            self.assertTrue(model.add_event(6, schema.EVENT_BURIAL_START))
            self.assertTrue(model.add_event(1, schema.EVENT_BURIAL_END))
            path = str(Path(folder) / "with_notes.gpkg")
            with patch.object(QInputDialog, "getText", return_value=("Survey notes", True)), \
                    patch.object(QMessageBox, "question", return_value=MESSAGE_BOX_YES), \
                    patch.object(QFileDialog, "getSaveFileName", return_value=(path, "")):
                builder._add_note_column()
            self.assertEqual(dock.store.gpkg_path, path)
            builder.refresh()
            table = builder.sections_table
            self.assertEqual([builder._section_for_row(i)["start_kp"] for i in range(3)], [6, 1, 0])
            self.assertEqual([builder._event_for_row(i)["kp"] for i in range(2)], [6, 1])
            chosen = builder._section_for_row(0)["section_id"]
            table.selectRow(0)
            builder.section_order.setCurrentIndex(builder.section_order.findData(1))
            self.assertEqual(builder._selected_section_ids(), [chosen])
            self.assertEqual(builder._section_for_row(2)["section_id"], chosen)
            custom = table.columnCount() - 1
            self.assertEqual(table.horizontalHeaderItem(custom).text(), "Survey notes")
            table.horizontalHeader().moveSection(table.horizontalHeader().visualIndex(custom), 1)
            table.item(2, custom).setText("Évidence, α")
            self.assertEqual(section_notes.values(next(s for s in model.sections if s["section_id"] == chosen)),
                             {"Survey notes": "Évidence, α"})
            builder.sections_filter.setText("unrelated filter")
            self.assertEqual(builder._selected_section_ids(), [])
            builder.sections_filter.clear()
            event = next(e for e in model.events if e["kp"] == 6)
            self.assertTrue(model.move_event(event["event_id"], 5.5, "crossing"))
            builder.refresh()
            table.selectRow(2)
            builder._apply_section_field("notes", "Review again")
            note = next(s["notes"] for s in model.sections if s["section_id"] == chosen)
            self.assertEqual(section_notes.manual_text(note), "Review again")
            self.assertIn("crossing", note)
            path = Path(folder) / "sections.csv"
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")):
                dock.review_tab._export_sections()
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(codecs.BOM_UTF8))
            content = raw.decode("utf-8-sig")
            self.assertIn("moved KP 6.000 to 5.500", content)
            first, *_ = csv.DictReader(io.StringIO("\n".join(line for line in content.splitlines() if not line.startswith("#"))))
            self.assertEqual(first["Survey notes"], "Évidence, α")

    def test_draft_depth_overlays_apply_revert_and_clear(self):
        with _Harness() as h:
            dock = h.dock
            model, bas = dock.model, dock.bas_tab
            model.update_plan({"scope_start_kp": 0, "scope_end_kp": 7})
            columns = [bas_model.make_column("DOL prediction"), bas_model.make_column("Cover estimate")]
            rows = [{"start_kp": 1, "end_kp": 5, "values": {"dol_prediction": "1 to 2", "cover_estimate": "0.5"}}]
            self.assertTrue(model.save_bas(rows, columns=columns))
            config = {"burial": {"value": "dol_prediction", "ground": True, "long": True},
                      "cover": {"value": "cover_estimate", "ground": True},
                      "slope_mode": "manual", "max_upslope_deg": 7}
            settings = ProfileGuidesDialog(config, model.bas_columns(), dock).settings()
            self.assertTrue(model.update_gen_params({"profile_guides": settings}, stale=False))
            QApplication.processEvents()
            bas.refresh()
            dock._guide_profile = PlanProfile(kps=[0, 3, 6], depths=[20, 23, 26])
            dock._refresh_depth_guides()
            ground, bathy = dock.ground_tab.plot.guides, dock.profile.guides
            self.assertEqual(list(ground.items["burial"][0].yData), [1, 1])
            self.assertTrue(ground.items["burial"][2].isVisible())
            self.assertEqual(list(bathy.items["burial"][1].yData), [23, 25, 27])
            self.assertNotIn("cover", bathy.items)
            dock._refresh_slope_limits()
            self.assertEqual(list(dock.profile._limit_curves["up"].yData), [7, 7])
            bas.table.item(0, 2).setText("2.75")
            QApplication.processEvents()
            self.assertEqual(list(ground.items["burial"][0].yData), [2.75, 2.75])
            self.assertIn("BAS draft", ground.legend.text())
            self.assertFalse(ground.items["burial"][2].isVisible())
            self.assertEqual(model.bas_rows[0]["values"]["dol_prediction"], "1 to 2")
            bas._revert()
            QApplication.processEvents()
            self.assertEqual(list(ground.items["burial"][1].yData), [2, 2])
            bas.table.item(0, 2).setText("3")
            bas._apply()
            QApplication.processEvents()
            self.assertEqual(model.bas_rows[0]["values"]["dol_prediction"], "3")
            self.assertNotIn("BAS draft", ground.legend.text())
            dock._guide_profile = None
            dock._refresh_depth_guides()
            self.assertIsNone(bathy.items["burial"][0].yData)
            self.assertIn("bathymetry", bathy.legend.text())
            model.create_plan("No guides", "plough")
            QApplication.processEvents()
            dock._refresh_depth_guides()
            self.assertIsNone(ground.items["burial"][0].yData)

    def test_limits_bas_target_and_surface_strip_survive_older_guide_edits(self):
        from ..qgis_compat import DIALOG_ACCEPTED
        from ..burial import burial_dock

        with _Harness() as h:
            dock, model = h.dock, h.dock.model
            model.update_plan({"scope_start_kp": 0, "scope_end_kp": 6, "target_burial_m": 3})
            columns = [bas_model.make_column("Required depth", bas_model.KIND_NUMBER),
                       bas_model.make_column("Surface material")]
            rows = [{"start_kp": a, "end_kp": b, "values": {"required_depth": val, "surface_material": label}}
                    for a, b, val, label in [(0, 2, "<0.5", "Fine sediment"), (2, 4, "1-2", "Coarse sediment"),
                                             (4, 6, ">2", "Rock and hard ground")]]
            self.assertTrue(model.save_bas(rows, columns=columns))
            dock.bas_tab.refresh()

            def pick(dialog):
                controls = dialog.depth_controls["bas_target"]
                controls["value"].setCurrentIndex(controls["value"].findData("required_depth"))
                controls["ground"].setChecked(True)
                controls["long"].setChecked(True)
                dialog.surface.setCurrentIndex(dialog.surface.findData("surface_material"))
                return DIALOG_ACCEPTED

            with patch.object(burial_dock, "qt_exec", side_effect=pick):
                dock.edit_profile_guides()
            saved = json.loads(h.store.get_plan(model.plan_id)["params_json"])
            self.assertNotIn("bas_target", saved["profile_guides"])
            self.assertEqual(saved["profile_bas_display"]["surface_class"], "surface_material")
            self.assertTrue(model.update_gen_params({"profile_guides": {"target": {"ground": True}}}, stale=False))
            QApplication.processEvents()  # The ground tab refreshes the plan's own numeric target.
            dock._guide_profile = PlanProfile(kps=[0, 1, 2, 3, 4, 5, 6], depths=[10, 11, 12, None, 14, 15, 16])
            dock._refresh_depth_guides()
            ground = dock.ground_tab.plot
            bathy = dock.profile.guides
            self.assertEqual(ground.guides.readout(0.5), ["BAS target < 0.5 m"])
            self.assertEqual(ground.guides.readout(4.5), ["BAS target > 2 m"])
            self.assertEqual(bathy.readout(3), [])
            self.assertEqual(list(bathy.limit_items["bas_target", ">"][0].yData), [16, 17, 18])
            self.assertEqual(list(bathy.limit_items["bas_target", ">"][1].getData()[1]), [17])
            self.assertEqual(ground._target_m, 3)
            bar = dock.profile._surface_class_bar
            self.assertEqual([e.label for e in bar.layer.events], [r["values"]["surface_material"] for r in rows])
            self.assertFalse(model.ground_units)
            bas = dock.bas_tab
            QApplication.processEvents()
            bas.table.item(0, 3).setText("Subcropping rock")
            bas.table.item(0, 2).setText("greater than 0.75 metres")
            QApplication.processEvents()
            self.assertEqual(bar.layer.events[0].label, "Subcropping rock")
            with patch.object(QMessageBox, "question", side_effect=AssertionError("recognised BAS depth")):
                bas._apply()
            self.assertEqual(model.bas_rows[0]["values"]["required_depth"], "greater than 0.75 metres")
            model.create_plan("No mapped fields", "plough")
            QApplication.processEvents()
            dock._refresh_depth_guides()
            self.assertTrue(bar.isHidden())
            self.assertIsNone(ground.guides.limit_items["bas_target", ">"][0].yData)
