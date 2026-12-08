"""Portable map exports from the same geometries and renderers as the Burial Planner map."""
from __future__ import annotations

import csv
import hashlib
import math
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from qgis.core import (NULL, QgsCoordinateReferenceSystem, QgsExpressionContextUtils,
                       QgsLineSymbol, QgsMarkerSymbol, QgsMemoryProviderUtils, QgsProject, QgsRenderContext,
                       QgsVectorFileWriter, QgsVectorLayer)
from qgis.PyQt.QtCore import QBuffer, QIODevice, QPointF, Qt
from qgis.PyQt.QtGui import QImage, QPainter

from ..processing.cable_lay_parsers import append_features_to_layer, fields_from_specs
from ..gpkg_writer import RenamingFieldConverter
from ..qgis_compat import FIELD_TYPE_STRING, GEOMETRY_POINT, VECTOR_WRITER_NO_ERROR, symbol_layer_property
from . import io_csv, map_layers, schema, section_notes
from .risk_scale import RiskScale


_STROKE_COLOR = symbol_layer_property("StrokeColor")


class _MapLayers:
    """Materialise fresh display features in memory without modifying the project or plan file."""

    def __init__(self, model):
        self.layers = []
        self.model = model
        args = (model.plan.get("name") or "plan", model.plan.get("rev_label") or "", model.plan_id)
        self.names = {schema.sections_layer_name(*args): ("Sections", map_layers.apply_sections_style),
                      schema.events_layer_name(*args): ("Events", map_layers.apply_events_style),
                      schema.hazards_layer_name(*args): ("Hazards", lambda layer: map_layers.apply_hazards_style(
                          layer, RiskScale.from_plan(model.plan)))}

    def write_spatial_layer(self, name, specs, wkb, rows):
        label, default_style = self.names[name]
        expected = len(getattr(self.model, label.lower()))
        if len(rows) != expected:
            raise ValueError(f"{expected - len(rows)} {label.lower()} could not be located on the plan route. "
                             "Check their KPs and locations before exporting.")
        if not rows:
            return
        if label == "Sections":
            specs = _section_fields(self.model, specs, rows)
        layer = QgsMemoryProviderUtils.createMemoryLayer(label, fields_from_specs(specs), wkb,
                                                         QgsCoordinateReferenceSystem("EPSG:4326"))
        append_features_to_layer(layer, rows)
        layer.updateExtents()
        live = map_layers.find_layer(QgsProject.instance(), self.model.store.gpkg_path, name)
        if live is not None and live.renderer():
            _copy_style(live, layer)
        else:
            default_style(layer)
        self.layers.append(layer)


def _section_fields(model, specs, rows):
    specs = list(specs)
    used = {name.casefold() for name, _ in specs}
    columns = io_csv.SECTION_COLUMNS + section_notes.note_columns(model.plan)
    extras = []
    numeric = {"start_rkp", "end_rkp", "start_lat", "start_lon", "end_lat", "end_lon"}
    for index, name in enumerate(columns):
        standard = index < len(io_csv.SECTION_COLUMNS)
        if standard and name.casefold() in used:
            continue
        field = name
        while field.casefold() in used:
            field = "Note " + field
        used.add(field.casefold())
        is_number = standard and name in numeric
        specs.append((field, "float" if is_number else "str"))
        extras.append((index, field, is_number))
    attributes = dict(io_csv.section_export_rows(model.plan, model.sections, model.tools, model.route))
    for row in rows:
        values = attributes[row["section_id"]]
        for index, field, is_number in extras:
            value = values[index]
            row[field] = (float(value) if value else None) if is_number else value
    return specs


def _copy_style(source, target):
    target.setRenderer(source.renderer().clone())
    if source.labeling():
        target.setLabeling(source.labeling().clone())
    target.setLabelsEnabled(source.labelsEnabled())


def plan_layers(model):
    if model.route is None and (model.sections or model.events):
        raise ValueError("Set the plan route to locate its sections and events.")
    if any(s.get("start_kp") in (None, "") or s.get("end_kp") in (None, "") for s in model.sections):
        raise ValueError("A section is missing a boundary KP. Set both boundaries before exporting.")
    if any(e.get("kp") in (None, "") for e in model.events):
        raise ValueError("An event is missing its route KP. Set the KP before exporting.")
    if any((h.get("lat") in (None, "") or h.get("lon") in (None, "")) and h.get("kp") in (None, "")
           for h in model.hazards):
        raise ValueError("A hazard has no location. Set its coordinates or route KP before exporting.")
    capture = _MapLayers(model)
    map_layers.write_plan_layers(capture, model.plan, model.sections, model.events, model.route,
                                 hazards=model.hazards, risk_checks=model.risk_checks, tools=model.tools,
                                 parts=("sections", "events", "hazards"))
    if not capture.layers:
        raise ValueError("This plan has no sections, events or hazards to export.")
    return capture.layers


def _element(parent, tag, value=None, **attributes):
    child = ET.SubElement(parent, tag, {k: _xml_text(v) for k, v in attributes.items()})
    if value is not None:
        child.text = _xml_text(value)
    return child


_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(value):
    return _INVALID_XML.sub("�", str(value))


def _value(value):
    return "" if value is None or value == NULL else str(value)


def _geometry(mark, geometry, point):
    if point:
        pt = geometry.asPoint()
        _element(_element(mark, "Point"), "coordinates", f"{pt.x():.12g},{pt.y():.12g}")
        return
    parts = geometry.asMultiPolyline() if geometry.isMultipart() else [geometry.asPolyline()]
    parent = _element(mark, "MultiGeometry") if len(parts) > 1 else mark
    for part in parts:
        line = _element(parent, "LineString")
        _element(line, "tessellate", "1")
        _element(line, "coordinates", " ".join(f"{p.x():.12g},{p.y():.12g}" for p in part))


def _kml_style(document, symbols, styles, icons, icon_folder, point, context, labels):
    if point:
        side = max(32, min(512, math.ceil(max(s.size(context) for s in symbols)) + 4))
        image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        icon_context = QgsRenderContext(context)
        icon_context.setPainter(painter)
        feature = icon_context.expressionContext().feature()
        try:
            for symbol in symbols:
                marker = symbol.clone()
                marker.startRender(icon_context, feature.fields())
                try:
                    marker.renderPoint(QPointF(side / 2, side / 2), feature, icon_context)
                finally:
                    marker.stopRender(icon_context)
        finally:
            painter.end()
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, "PNG"):
            raise ValueError("Could not render a point symbol for KML.")
        png = bytes(buffer.data())
        filename = hashlib.sha256(png).hexdigest()[:24] + ".png"
        icons[filename] = png
        key = ("point", filename, labels)
    else:
        symbol = symbols[-1]
        colour = symbol.color()
        stroke = symbol.symbolLayer(symbol.symbolLayerCount() - 1)
        if _STROKE_COLOR is not None and stroke is not None and stroke.hasDataDefinedProperties():
            prop = stroke.dataDefinedProperties().property(_STROKE_COLOR)
            if prop.isActive():
                colour, _ok = prop.valueAsColor(context.expressionContext(), colour)
        alpha = round(colour.alpha() * symbol.opacity())
        abgr = f"{alpha:02x}{colour.blue():02x}{colour.green():02x}{colour.red():02x}"
        width = symbol.width(context)
        key = ("line", abgr, round(width, 3))
    if key not in styles:
        ident = f"style{len(styles) + 1}"
        styles[key] = ident
        style = _element(document, "Style", id=ident)
        if point:
            icon = _element(style, "IconStyle")
            _element(icon, "scale", f"{side / 32:g}")
            _element(_element(icon, "Icon"), "href", quote(icon_folder + "/" + filename))
            _element(icon, "hotSpot", x="0.5", y="0.5", xunits="fraction", yunits="fraction")
            if not labels:
                _element(_element(style, "LabelStyle"), "scale", "0")
        else:
            line = _element(style, "LineStyle")
            _element(line, "color", abgr)
            _element(line, "width", key[2])
    return styles[key]


def _kml(layers, plan_name, icon_folder, map_settings):
    root = ET.Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    document = _element(root, "Document")
    _element(document, "name", plan_name)
    icons, styles, folders = {}, {}, []
    for layer in layers:
        folder = ET.Element("Folder")
        folders.append(folder)
        _element(folder, "name", layer.name())
        point = layer.geometryType() == GEOMETRY_POINT
        context = QgsRenderContext.fromMapSettings(map_settings) if map_settings is not None else QgsRenderContext()
        if map_settings is None:
            context.setScaleFactor(96 / 25.4)
        expression = context.expressionContext()
        expression.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
        expression.setFields(layer.fields())
        context.setExpressionContext(expression)
        renderer = layer.renderer().clone()
        renderer.startRender(context, layer.fields())
        rendered = {}
        try:
            for feature in layer.getFeatures():
                context.expressionContext().setFeature(feature)
                symbols = renderer.symbolsForFeature(feature, context)
                if not symbols:
                    # A register can contain a user event type outside the default style rules.
                    symbols = [QgsMarkerSymbol.createSimple({"name": "circle", "color": "#777777"}) if point
                               else QgsLineSymbol.createSimple({"line_color": "#777777"})]
                legend = tuple(sorted(renderer.legendKeysForFeature(feature, context)))
                dynamic = any(symbol.hasDataDefinedProperties() for symbol in symbols)
                signature = (legend, feature.id() if dynamic or not legend else None)
                if signature not in rendered:
                    rendered[signature] = _kml_style(document, symbols, styles, icons, icon_folder, point, context,
                                                     layer.labelsEnabled())
                mark = _element(folder, "Placemark")
                name = feature["label"] if point else feature["section_ref"]
                if point and _value(feature["kp"]):
                    name = f"{_value(name)} KP {float(feature['kp']):.3f}"
                _element(mark, "name", _value(name))
                _element(mark, "styleUrl", "#" + rendered[signature])
                data = _element(mark, "ExtendedData")
                for field, value in zip(layer.fields(), feature.attributes()):
                    _element(_element(data, "Data", name=field.name()), "value", _value(value))
                _geometry(mark, feature.geometry(), point)
        finally:
            renderer.stopRender(context)
    document.extend(folders)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), icons


class _DbfValues(RenamingFieldConverter):
    def __init__(self, fields):
        names = fields.names()
        taken = {name.lower() for name in names if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,9}", name)}
        short = {"section_ref": "sect_ref", "skip_handling": "skip_hand", "crossing_angle_deg": "cross_deg",
                 "target_burial_m": "target_m", "tool_config": "tool_cfg", "reasons_text": "reason_txt"}
        renamed = {}
        for name in names:
            if name.lower() in taken and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,9}", name):
                continue
            stem = short.get(name) or re.sub("[^A-Za-z0-9_]", "_", name)
            if not stem[:1].isalpha():
                stem = "f_" + stem
            candidate = stem[:10]
            suffix = 1
            while candidate.lower() in taken:
                suffix += 1
                candidate = stem[:10 - len(str(suffix))] + str(suffix)
            renamed[name] = candidate
            taken.add(candidate.lower())
        super().__init__(renamed)

    def fieldDefinition(self, field):
        result = super().fieldDefinition(field)
        if field.type() == FIELD_TYPE_STRING:
            result.setLength(254)
        return result

    def convert(self, index, value):
        if isinstance(value, str):
            return value.encode("utf-8")[:254].decode("utf-8", errors="ignore")
        return value


def _shapefiles(layers, folder):
    for layer in layers:
        stem = folder / layer.name()
        shp = stem.with_suffix(".shp")
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "ESRI Shapefile"
        options.fileEncoding = "UTF-8"
        converter = _DbfValues(layer.fields())
        options.fieldValueConverter = converter
        result = QgsVectorFileWriter.writeAsVectorFormatV3(layer, str(shp), QgsProject.instance().transformContext(),
                                                            options)
        if result[0] != VECTOR_WRITER_NO_ERROR:
            raise OSError(f"Could not write {shp.name}: {result[1]}")
        exported = QgsVectorLayer(str(shp), layer.name(), "ogr")
        if not exported.isValid() or exported.featureCount() != layer.featureCount():
            raise OSError(f"Could not verify every feature in {shp.name}.")
        _copy_style(layer, exported)
        # Preserve expressions in custom QGIS styles referring to long source field names.
        for original, actual in zip(layer.fields(), exported.fields()):
            if original.name() != actual.name():
                exported.addExpressionField('"' + actual.name() + '"', original)
        message, ok = exported.saveNamedStyle(str(stem.with_suffix(".qml")))
        if not ok:
            raise OSError(message)
        has_long_text = any(isinstance(v, str) and len(v.encode("utf-8")) > 254
                            for f in layer.getFeatures() for v in f.attributes())
        if has_long_text:
            with stem.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(layer.fields().names())
                writer.writerows([_value(v) for v in f.attributes()] for f in layer.getFeatures())
        del exported


def export_plan(model, destination, map_settings=None):
    """Publish a complete KML, KMZ or zipped Shapefile set after writing it in staging."""
    path = Path(destination)
    fmt = path.suffix.lower()
    if fmt not in (".kml", ".kmz", ".zip"):
        raise ValueError("Choose a .kml, .kmz or .zip destination.")
    layers = plan_layers(model)
    with tempfile.TemporaryDirectory(prefix=".burial-export-", dir=path.parent) as temp:
        folder = Path(temp)
        output = folder / "delivery"
        if fmt == ".zip":
            _shapefiles(layers, folder)
            files = sorted(folder.iterdir())
            with ZipFile(output, "w", ZIP_DEFLATED) as archive:
                for part in files:
                    archive.write(part, part.name)
        else:
            icon_folder = "icons" if fmt == ".kmz" else path.stem + "_icons"
            xml, icons = _kml(layers, model.plan.get("name") or "Burial plan", icon_folder, map_settings)
            if fmt == ".kmz":
                with ZipFile(output, "w", ZIP_DEFLATED) as archive:
                    archive.writestr("doc.kml", xml)
                    for name, png in icons.items():
                        archive.writestr(icon_folder + "/" + name, png)
            else:
                output.write_bytes(xml)
                if icons:
                    assets = path.parent / icon_folder
                    assets.mkdir(exist_ok=True)
                    for name, png in icons.items():
                        staged = folder / name
                        staged.write_bytes(png)
                        os.replace(staged, assets / name)
        os.replace(output, path)
    return {layer.name(): layer.featureCount() for layer in layers}
