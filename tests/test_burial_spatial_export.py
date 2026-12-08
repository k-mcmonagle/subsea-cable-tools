"""Round-trip styled plan map exports with real QGIS geometries, formats and renderers."""
import csv
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import unquote
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from osgeo import ogr
from qgis.core import (QgsCoordinateReferenceSystem, QgsLineSymbol, QgsProperty, QgsRectangle,
                       QgsSingleSymbolRenderer, QgsVectorLayer)
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtGui import QImage
from ..burial import schema
from ..burial.plan_model import PlanModel
from ..burial.spatial_export import export_plan
from ..burial.store import DetachedStore
from ..burial.tabs import review_tab
from ..qgis_compat import symbol_layer_property
from .test_burial_cpt_qgis import route

REQUIRES_QGIS = True
NS = {"k": "http://www.opengis.net/kml/2.2"}


class MapExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        sections = [dict(section_id="s1", plan_id="p", kind=schema.SECTION_BURIAL, start_kp=10, end_kp=12,
                         notes="Sand & clay " * 50),
                    dict(section_id="s2", plan_id="p", kind=schema.SECTION_SKIP, start_kp=12, end_kp=14)]
        events = [dict(event_id=f"e{i}", plan_id="p", seq=i, event_type=kind, kp=kp, status=status) for
                  i, (kind, kp, status) in enumerate([(schema.EVENT_BURIAL_START, 10, "confirmed"),
                                                      (schema.EVENT_BURIAL_END, 12, "candidate")])]
        self.model = SimpleNamespace(plan_id="p", plan={"plan_id": "p", "name": "Plan & survey", "method": "plough"},
                                      sections=sections, events=events, hazards=[dict(hazard_id="h", plan_id="p",
                                      label="Rock & boulder", risk="high", kp=13, lat=50.001, lon=0.06)],
                                      tools=[], risk_checks=[], route=route(), store=SimpleNamespace(gpkg_path=""))
        self.model.plan.update(target_burial_m=1.5, params_json=json.dumps(
            {"section_note_columns": ["Original survey note", "start_lat"]}))
        self.model.sections[0]["user_notes_json"] = json.dumps(
            {"Original survey note": "Reviewed <A>", "start_lat": "Survey position checked"})

    def test_kml_and_kmz_symbols_geometry_attributes(self):
        for fmt in (".kml", ".kmz"):
            path = self.folder / ("Survey & map" + fmt)
            self.assertEqual(export_plan(self.model, path), {"Sections": 2, "Events": 2, "Hazards": 1})
            if fmt == ".kmz":
                with ZipFile(path) as archive:
                    root = ET.fromstring(archive.read("doc.kml"))
                    icons = {n: archive.read(n) for n in archive.namelist() if n.endswith(".png")}
            else:
                root = ET.parse(path)
                icons = {p.relative_to(self.folder).as_posix(): p.read_bytes()
                         for p in self.folder.rglob("*.png")}
            folders = {f.find("k:name", NS).text: f for f in root.findall(".//k:Folder", NS)}
            self.assertEqual(set(folders), {"Sections", "Events", "Hazards"})
            self.assertEqual(len(root.findall(".//k:Point", NS)), 3)
            self.assertEqual(len(root.findall(".//k:LineString", NS)), 2)
            self.assertEqual(set(e.text for e in root.findall(".//k:LineStyle/k:color", NS)),
                             {"ff3b7f1b", "ff2827d6"})
            events = folders["Events"].findall("k:Placemark/k:styleUrl", NS)
            self.assertNotEqual(events[0].text, events[1].text)
            for href in root.findall(".//k:Icon/k:href", NS):
                self.assertFalse(QImage.fromData(icons[unquote(href.text)]).isNull())
            self.assertEqual(folders["Sections"].find(".//k:Data[@name='notes']/k:value", NS).text,
                             self.model.sections[0]["notes"])
            self.assertEqual(folders["Sections"].find(".//k:Data[@name='Original survey note']/k:value", NS).text,
                             "Reviewed <A>")
            self.assertEqual(folders["Sections"].find(".//k:Data[@name='Note start_lat']/k:value", NS).text,
                             "Survey position checked")
            self.assertIn("1.5", folders["Sections"].find(".//k:Data[@name='target_burial_m']/k:value", NS).text)
            hazard = folders["Hazards"].find(".//k:coordinates", NS).text
            self.assertEqual(hazard, "0.06,50.001")

    def test_zipped_shapefiles_with_styles_and_full_text(self):
        path = self.folder / "survey.zip"
        export_plan(self.model, path)
        with ZipFile(path) as archive:
            archive.extractall(self.folder)
        for name, count in (("Sections", 2), ("Events", 2), ("Hazards", 1)):
            for ext in (".shp", ".shx", ".dbf", ".prj", ".qml"):
                self.assertTrue((self.folder / (name + ext)).is_file())
            layer = QgsVectorLayer(str(self.folder / (name + ".shp")), name, "ogr")
            self.assertTrue(layer.isValid())
            self.assertEqual(layer.featureCount(), count)
            self.assertEqual(layer.crs().authid(), "EPSG:4326")
            self.assertEqual(layer.renderer().type(), "RuleRenderer")
            del layer
            dataset = ogr.Open(str(self.folder / (name + ".shp")))
            self.assertTrue(all(not f.GetGeometryRef().IsEmpty() for f in dataset.GetLayer()))
            del dataset
        with (self.folder / "Sections.csv").open(encoding="utf-8-sig") as stream:
            self.assertEqual(next(csv.DictReader(stream))["notes"], self.model.sections[0]["notes"])

    def test_kml_uses_current_layer_renderer_and_feature_colours(self):
        from ..burial import spatial_export
        layer = QgsVectorLayer("LineString?crs=EPSG:4326", "styled sections", "memory")
        symbol = QgsLineSymbol.createSimple({"line_width": "2"})
        symbol.symbolLayer(0).setDataDefinedProperty(symbol_layer_property("StrokeColor"),
            QgsProperty.fromExpression("if(\"kind\"='burial', '#003366', '#eecc22')"))
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        path = self.folder / "custom.kml"
        with patch.object(spatial_export.map_layers, "find_layer", side_effect=[layer, None, None]):
            export_plan(self.model, path)
        root = ET.parse(path)
        self.assertEqual({e.text for e in root.findall(".//k:LineStyle/k:color", NS)}, {"ff663300", "ff22ccee"})

    def test_export_menu_alongside_csv(self):
        model = PlanModel(DetachedStore(""))
        for key in ("plan", "sections", "events", "hazards", "route"):
            setattr(model, key, getattr(self.model, key))
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        canvas.setExtent(QgsRectangle(-0.05, 49.95, 0.15, 50.05))
        tab = review_tab.ReviewTab(model, SimpleNamespace(canvas=canvas))
        self.addCleanup(tab.close)
        actions = {action.text(): action for action in tab.export_button.menu().actions()}
        self.assertTrue({"Events CSV…", "Sections CSV…", "Hazards CSV…"}.issubset(actions))
        for label, ext in (("Plan map (KML / KMZ)…", ".kmz"), ("Plan map (zipped Shapefiles)…", ".zip")):
            with patch.object(review_tab.QFileDialog, "getSaveFileName",
                              return_value=(str(self.folder / "Map"), "Files (*" + ext + ")")):
                actions[label].trigger()
            self.assertTrue((self.folder / ("Map" + ext)).is_file())
            self.assertIn("2 sections", tab.status_label.text())

    def test_missing_geometry_preserves_existing_export(self):
        path = self.folder / "original.kml"
        path.write_text("previous")
        self.model.events[0]["kp"] = 100
        with self.assertRaisesRegex(ValueError, "could not be located"):
            export_plan(self.model, path)
        self.assertEqual(path.read_text(), "previous")
        self.model.route = route(start_kp=0)
        self.model.sections, self.model.events = [], []
        self.model.hazards = [{"hazard_id": "without position"}]
        with self.assertRaisesRegex(ValueError, "no location"):
            export_plan(self.model, path)
        self.assertEqual(path.read_text(), "previous")
