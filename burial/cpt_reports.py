"""Original CPT reports and their references to the survey and the plan route."""
from __future__ import annotations

from collections import defaultdict
import json
import os

from ..geotech.positions import compact


EXTENSIONS = (".pdf", ".png")
REPORT_GROUP = "__cpt_reports__"


def absolute_path(path, gpkg_path):
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(gpkg_path)), path)) if path else ""


def portable_path(path, anchor_file):
    """Store a link relative to its owning file when both are on the same drive."""
    if not path:
        return ""
    try:
        path = os.path.relpath(path, os.path.dirname(os.path.abspath(anchor_file)))
    except ValueError:
        pass  # A path across Windows drives cannot be made relative.
    return path.replace(os.sep, "/")


class ReportFolder:
    """Index each referenced directory at most once during CSV matching."""

    def __init__(self, folder):
        self.folder = folder
        self._files = {}

    def _candidates(self, directory, filename):
        if directory not in self._files:
            files = defaultdict(list)
            if os.path.isdir(directory):
                with os.scandir(directory) as entries:
                    for entry in entries:
                        stem, ext = os.path.splitext(entry.name)
                        if ext.lower() in EXTENSIONS and entry.is_file():
                            files[stem.casefold()].append(entry.path)
            self._files[directory] = files
        stem, ext = os.path.splitext(filename)
        return self._files[directory].get((stem if ext.lower() in EXTENSIONS else filename).casefold(), [])

    def match(self, reference, name):
        value = (reference or name).strip().replace("\\", os.sep)
        if not value:
            return "", "Choose a report"
        path = os.path.normpath(os.path.join(self.folder, value))
        directory, filename = os.path.split(path)
        # Older lists can include somebody else's sync root or an obsolete image filename.
        for folder, leaf in dict.fromkeys(((directory, filename), (self.folder, filename), (self.folder, name))):
            if not leaf:
                continue
            candidate = os.path.join(folder, leaf)
            if os.path.splitext(leaf)[1].lower() in EXTENSIONS and os.path.isfile(candidate):
                return candidate, ""
            matches = self._candidates(folder, leaf)
            if len(matches) == 1:
                return matches[0], ""
            if matches:
                return path, "Several matching files — choose one"
        return path, "File missing — choose a report"


class AgsNames:
    def __init__(self, cpts):
        self.exact = defaultdict(list)
        self.loose = defaultdict(list)
        for cpt in cpts:
            name = cpt["name"]
            self.exact[name.casefold()].append(cpt["cpt_id"])
            self.loose[compact(name)].append(cpt["cpt_id"])

    def match(self, name):
        matches = self.exact.get(name.casefold()) or self.loose.get(compact(name)) or []
        if len(matches) == 1:
            return matches[0], ""
        return "", "Choose an AGS test or Report only" if matches else ""


def route_basis(model):
    if model.route is None:
        return ""
    geometry = model.route_geometry_fingerprint()
    if not geometry:
        return ""
    return json.dumps([model.plan.get("rpl_id") or "", geometry,
                       model.route.start_kp_km, *model.kp_mode()], separators=(",", ":"))


def display_headers(measured, reports):
    """Join by stable AGS id. Orphaned links retain the original report and position."""
    headers = {c["cpt_id"]: dict(c) for c in measured}
    for report in reports:
        cpt = headers.get(report.get("ags_id"))
        if cpt is None:
            cpt = {"cpt_id": report["report_id"], "name": report["name"], "report_only": True,
                   "campaign_id": REPORT_GROUP, "readings": 0,
                   "source_file": os.path.basename(report["path"])}
            headers[cpt["cpt_id"]] = cpt
        cpt.setdefault("reports", []).append(report)
        if cpt.get("lat") is None and report.get("lat") is not None:
            cpt.update(lat=report["lat"], lon=report["lon"], position_source="Report coordinates")
            if report.get("kp") is not None:
                cpt.update(kp_anchor=report, position_source="KP on " + report["route_label"])
    return headers
