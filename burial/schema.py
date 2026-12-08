# -*- coding: utf-8 -*-
"""Burial Planner GeoPackage schema.

Declarative field specs for the ``bp_*`` registry tables plus the per-plan
spatial layer schemas, following the Workbench/Planner conventions:
``(name, type_str)`` field specs with ``str``/``float``/``int`` type strings,
geometryless registry tables, UUIDv7 ids, UTC ISO-8601 timestamps.

Table overview:

- bp_meta        key/value store (schema_version, created_utc)
- bp_plan        burial plan headers (method, RPL reference, scope, direction)
- bp_input       registered data inputs beyond the RPL (input-register style)
- bp_rule        the exclusion stack, plan-scoped; field-compatible with
                 wb_rule so rules copy losslessly between the tools
- bp_generation  one row per algorithm run (frozen snapshot + fingerprints)
- bp_event       burial events (PLDN/PLUP etc.); KP is the sole edit surface
- bp_section     derived sections (burial | skip | insufficient_info)
- bp_change_log  append-only change log with before/after JSON
- bp_tool        project-scoped Burial Tools registry (ploughs, trenchers…)
                 with per-tool configurations and an optional DXF footprint
- bp_analysis    latest Exclusions recompute / Risk Profile run per plan
                 (derived display state + currency fingerprints)
- bp_cpt_campaign / bp_cpt / bp_cpt_data
                 project-scoped cone penetration tests imported from AGS
                 files (+ an optional position/summary table): one row per
                 import, one header row and one readings row per CPT

Plan-keyed tables are listed once in ``PLAN_CHILD_TABLES`` (delete /
duplicate coverage).

No engineering values are shipped here: criteria values, buffers and limits
are user-entered, each with a source-reference field.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

# Shared primitives (UUIDv7 ids, UTC timestamps, slug/paths). Pure python.
from ..workbench.schema import (  # noqa: F401  (re-exported for the package)
    gpkg_folder_for,
    new_id,
    sanitize_slug,
    utc_now_iso,
)

SCHEMA_VERSION = 14
# Ordinary plans use the last format the preceding plugin can edit in place.
SHARED_SCHEMA_VERSION = 13

# Registry table names ------------------------------------------------------
TABLE_META = "bp_meta"
TABLE_PLAN = "bp_plan"
TABLE_INPUT = "bp_input"
TABLE_RULE = "bp_rule"
TABLE_GENERATION = "bp_generation"
TABLE_EVENT = "bp_event"
TABLE_SECTION = "bp_section"
TABLE_CHANGE_LOG = "bp_change_log"
TABLE_PROFILE = "bp_profile"
TABLE_RISK_CHECK = "bp_risk_check"
TABLE_HAZARD = "bp_hazard"
TABLE_TOOL = "bp_tool"
TABLE_PATH_RESULT = "bp_path_result"
TABLE_LAYBACK_PROFILE = "bp_layback_profile"
TABLE_VESSEL = "bp_vessel"
TABLE_GROUND_UNIT = "bp_ground_unit"
TABLE_GROUND_PROFILE = "bp_ground_profile"
TABLE_GROUND_DATASET = "bp_ground_dataset"
TABLE_GROUND_CLASS = "bp_ground_class"
TABLE_BAS_ROW = "bp_bas_row"
TABLE_ANALYSIS = "bp_analysis"
TABLE_CPT_CAMPAIGN = "bp_cpt_campaign"
TABLE_CPT = "bp_cpt"
TABLE_CPT_DATA = "bp_cpt_data"
TABLE_CPT_REPORT = "bp_cpt_report"

FieldSpec = Tuple[str, str]

META_FIELDS: List[FieldSpec] = [
    ("key", "str"),
    ("value", "str"),
]

# Methods -------------------------------------------------------------------
METHOD_PLOUGH = "plough"
METHOD_TRENCHER = "trencher"
# Legacy id: ROV jet trenching folded into the single Trencher method
# (schema v7). Kept as a constant so old data/exports keep resolving.
METHOD_ROV_JET = "rov_jet"
# Post-lay tools and inspection (multi-tool plans). Sections carry their
# tool's type, so one plan can mix Plough, PLB (trencher / MFE) and
# Inspection ranges; the plan method is only the default.
METHOD_MFE = "mfe"
METHOD_INSPECTION = "inspection"
METHODS: List[str] = [METHOD_PLOUGH, METHOD_TRENCHER, METHOD_MFE,
                      METHOD_INSPECTION]  # enum open by design

METHOD_LABELS: Dict[str, str] = {
    METHOD_PLOUGH: "Plough",
    METHOD_TRENCHER: "Trencher / ROV",
    METHOD_MFE: "Mass Flow Excavator",
    METHOD_INSPECTION: "Inspection",
}
# Methods that bury in a post-lay pass (labelled Start PLB / End PLB).
PLB_METHODS = (METHOD_TRENCHER, METHOD_MFE)

# Method ids seen in older data / the Workbench Assessment tool, mapped to
# the Burial Planner vocabulary. Workbench DEFAULT_ASSESSMENT_METHODS uses
# "jet"; plans/rules written before v7 use "rov_jet". Both mean trencher
# burial here — a rule or plan must not change behaviour because of the
# spelling.
_METHOD_ALIASES: Dict[str, str] = {
    "jet": METHOD_TRENCHER,
    METHOD_ROV_JET: METHOD_TRENCHER,
    "rov": METHOD_TRENCHER,
    "plb": METHOD_TRENCHER,
    "mass_flow": METHOD_MFE,
    "mass flow excavator": METHOD_MFE,
}


def normalise_method(value: str) -> str:
    """Canonical method id for ``value`` (aliases mapped, unknowns kept)."""
    value = (value or "").strip()
    return _METHOD_ALIASES.get(value.lower(), value)


def normalise_methods(values) -> List[str]:
    """Canonicalise a method-id list, preserving order, dropping duplicates."""
    out: List[str] = []
    for value in values or []:
        method = normalise_method(str(value))
        if method and method not in out:
            out.append(method)
    return out

# Plan status ---------------------------------------------------------------
PLAN_STATUS_DRAFT = "draft"
PLAN_STATUS_STALE = "stale"
PLAN_STATUS_ISSUED = "issued"

PLAN_FIELDS: List[FieldSpec] = [
    ("plan_id", "str"),
    ("name", "str"),
    ("description", "str"),
    ("notes", "str"),
    ("method", "str"),               # one of METHODS (open enum)
    ("rpl_id", "str"),               # Workbench rpl_id ("" for a bare line layer)
    ("rpl_name", "str"),             # snapshot
    ("rpl_revision", "str"),         # Workbench rev_label snapshot
    ("rpl_gpkg_path", "str"),        # snapshot
    ("rpl_fingerprint", "str"),      # modified_utc/hash snapshot (stale detection)
    ("scope_start_kp", "float"),
    ("scope_end_kp", "float"),
    ("direction", "int"),            # +1 with increasing KP, -1 against
    ("target_burial_m", "float"),    # informational in v1
    ("params_json", "str"),          # plan-level settings, including risk_scale
    #                                  (min_section_km, sliver_tol_km,
    #                                   coarse_step_m, refine_tol_m)
    ("status", "str"),               # "" | draft | stale | issued
    ("rev_label", "str"),
    ("supersedes_id", "str"),
    ("created_utc", "str"),
    ("modified_utc", "str"),
]

# Input roles ---------------------------------------------------------------
INPUT_ROLE_BATHY = "bathy"
INPUT_ROLE_CROSSINGS_POINTS = "crossings_points"
INPUT_ROLE_CROSSINGS_LINES = "crossings_lines"
INPUT_ROLE_SOILS = "soils_polygons"
INPUT_ROLE_OTHER = "other"
INPUT_ROLES: List[str] = [
    INPUT_ROLE_BATHY,
    INPUT_ROLE_CROSSINGS_POINTS,
    INPUT_ROLE_CROSSINGS_LINES,
    INPUT_ROLE_SOILS,
    INPUT_ROLE_OTHER,
]

INPUT_ROLE_LABELS: Dict[str, str] = {
    INPUT_ROLE_BATHY: "Bathymetry",
    INPUT_ROLE_CROSSINGS_POINTS: "Crossings (points)",
    INPUT_ROLE_CROSSINGS_LINES: "Crossings (lines)",
    INPUT_ROLE_SOILS: "Seabed soils (polygons)",
    INPUT_ROLE_OTHER: "Other",
}

INPUT_FIELDS: List[FieldSpec] = [
    ("input_id", "str"),
    ("plan_id", "str"),
    ("role", "str"),
    ("layer_name", "str"),
    ("layer_source", "str"),         # normalised provider source path
    ("layer_id_hint", "str"),        # project layer id (hint only)
    ("config_json", "str"),          # role-specific; bathy = DepthSourceConfig dict
    # Input Data Register metadata (all optional)
    ("originator", "str"),
    ("revision", "str"),
    ("status", "str"),               # current | superseded
    ("received_utc", "str"),
    ("quality", "str"),              # high | moderate | low | insufficient | ""
    ("notes", "str"),
]

# Criterion classes (plough burial engineering guide terminology) -----------
CRITERION_NON_DEVIABLE = "non_deviable"
CRITERION_PROJECT = "project"
CRITERION_SCREENING = "screening"
CRITERION_CLASSES: List[str] = [
    CRITERION_NON_DEVIABLE, CRITERION_PROJECT, CRITERION_SCREENING,
]

CRITERION_LABELS: Dict[str, str] = {
    CRITERION_NON_DEVIABLE: "Non-Deviable Requirement",
    CRITERION_PROJECT: "Project Exclusion Criterion",
    CRITERION_SCREENING: "Screening Criterion",
}

# Rule kinds/actions are the shared engine's (workbench.schema RULE_KIND_* /
# RULE_ACTION_*). bp_rule is wb_rule plus plan_id, criterion_class and
# source_ref, so rules copy losslessly between the tools (extra columns
# dropped on copy to the Workbench, defaulted on copy from it).
# One Burial-Planner-only kind exists: a data-coverage check contributes
# no-data (Insufficient Information) instead of a footprint — route outside
# the selected coverage (configured bathymetry, or a coverage polygon
# input) is flagged as having no evaluable data, and never excludes.
# Older plugin versions skip the unknown kind with a per-rule warning.
RULE_KIND_COVERAGE = "data_coverage"
RULE_FIELDS: List[FieldSpec] = [
    ("rule_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("name", "str"),
    ("enabled", "int"),
    ("kind", "str"),                 # threshold_profile | proximity | polygon_class | kp_range_table | manual
    ("action", "str"),               # exclude | risk | allow
    ("risk_level", "int"),
    ("criterion_class", "str"),      # non_deviable | project | screening
    ("source_ref", "str"),           # document + revision the value comes from
    ("methods_json", "str"),
    ("config_json", "str"),          # kind payload + scope_ranges / extend_m /
    #                                  influence_before_m / influence_after_m /
    #                                  buffer_field / slope + band keys / input_id
    ("notes", "str"),
]

GENERATION_FIELDS: List[FieldSpec] = [
    ("generation_id", "str"),
    ("plan_id", "str"),
    ("run_utc", "str"),
    ("active", "int"),
    ("rules_snapshot_json", "str"),
    ("params_json", "str"),
    ("inputs_fingerprint_json", "str"),
    ("summary_json", "str"),
    ("proposal_diff_json", "str"),
]

# Event types ---------------------------------------------------------------
EVENT_BURIAL_START = "BURIAL_START"
EVENT_BURIAL_END = "BURIAL_END"
# Reserved for the range-event roadmap; not emitted in v1.
EVENT_RESERVED_TYPES: List[str] = [
    "DEPLOY_START", "DEPLOY_END", "LIFT", "LOWER", "TRANSIT_START", "TRANSIT_END",
]

# Display labels: generic semantics, per-method vocabulary. Generic terms
# appear only in code/schema, never in plough-mode UI (spec D4). Consumed via
# ``events.event_label`` — kept here so every per-method vocabulary (labels,
# section codes, kind labels) lives in one module.
METHOD_EVENT_LABELS: Dict[str, Dict[str, str]] = {
    METHOD_PLOUGH: {
        EVENT_BURIAL_START: "PLDN",
        EVENT_BURIAL_END: "PLUP",
    },
    # Every post-lay burial tool shares the PLB vocabulary (kept simple on
    # purpose: PLDN/PLUP for ploughs, Start/End PLB for everything else).
    METHOD_TRENCHER: {
        EVENT_BURIAL_START: "Start PLB",
        EVENT_BURIAL_END: "End PLB",
    },
    METHOD_MFE: {
        EVENT_BURIAL_START: "Start PLB",
        EVENT_BURIAL_END: "End PLB",
    },
    METHOD_INSPECTION: {
        EVENT_BURIAL_START: "Start Inspection",
        EVENT_BURIAL_END: "End Inspection",
    },
}

EVENT_SOURCE_AUTO = "auto"
EVENT_SOURCE_MANUAL = "manual"
EVENT_SOURCE_IMPORT = "import"
EVENT_SOURCE_CLIENT = "client_proposal"

EVENT_STATUS_CANDIDATE = "candidate"
EVENT_STATUS_CONFIRMED = "confirmed"
EVENT_STATUS_CONFLICT = "conflict"

EVENT_FIELDS: List[FieldSpec] = [
    ("event_id", "str"),
    ("plan_id", "str"),
    ("generation_id", "str"),        # "" for manual/import events
    ("seq", "int"),
    ("event_type", "str"),
    ("kp", "float"),                 # authoritative position
    ("end_kp", "float"),             # reserved for range events; NULL in v1
    ("lat", "float"),                # derived WGS84 (never directly editable)
    ("lon", "float"),
    ("depth_m", "float"),            # sampled, nullable
    ("source", "str"),               # auto | manual | import | client_proposal
    ("status", "str"),               # candidate | confirmed | conflict
    ("locked", "int"),
    ("notes", "str"),
]

# Sections ------------------------------------------------------------------
SECTION_BURIAL = "burial"
SECTION_SKIP = "skip"
SECTION_INSUFFICIENT = "insufficient_info"

SECTION_STATE_CANDIDATE = "candidate"
SECTION_STATE_FINAL = "final"

CONCLUSION_NORMAL = "normal_envelope"
CONCLUSION_CONDITIONAL = "conditional_envelope"
CONCLUSION_OUTSIDE = "outside_envelope"
CONCLUSION_INSUFFICIENT = "insufficient_information"
CONCLUSION_NOT_SELECTED = "not_selected"
CONCLUSIONS: List[str] = [
    CONCLUSION_NORMAL, CONCLUSION_CONDITIONAL, CONCLUSION_OUTSIDE,
    CONCLUSION_INSUFFICIENT, CONCLUSION_NOT_SELECTED,
]

CONCLUSION_LABELS: Dict[str, str] = {
    "": "",
    CONCLUSION_NORMAL: "Within Normal Operating Envelope",
    CONCLUSION_CONDITIONAL: "Within Conditional Operating Envelope",
    CONCLUSION_OUTSIDE: "Outside Operating Envelope",
    CONCLUSION_INSUFFICIENT: "Insufficient Information",
    CONCLUSION_NOT_SELECTED: "Not Selected",
}

CONFIDENCE_VALUES: List[str] = ["high", "moderate", "low", "insufficient"]

# How a skip is executed operationally: recover the burial tool to deck, or
# transit with the tool suspended mid-water. Default "" = TBC.
SKIP_HANDLING_TBC = ""
SKIP_HANDLING_RECOVER = "recover_to_deck"
SKIP_HANDLING_MIDWATER = "midwater_transit"
SKIP_HANDLING_VALUES: List[str] = [
    SKIP_HANDLING_TBC, SKIP_HANDLING_RECOVER, SKIP_HANDLING_MIDWATER,
]
SKIP_HANDLING_LABELS: Dict[str, str] = {
    SKIP_HANDLING_TBC: "TBC",
    SKIP_HANDLING_RECOVER: "Recover to deck",
    SKIP_HANDLING_MIDWATER: "Mid-water transit",
}

# Working section references ("PS-01", "SK-02", …): a short, human-usable ID
# for tables, exports and documentation. Derived — never stored — so it always
# reflects the current partition: sections are numbered per kind in travel
# order (direction -1 counts from the high-KP end). Codes follow the method
# vocabulary (plough sections use PS regardless of review state).
_SECTION_REF_CODES_DEFAULT: Dict[str, str] = {
    SECTION_BURIAL: "BS",
    SECTION_SKIP: "SK",
    SECTION_INSUFFICIENT: "II",
}
_SECTION_REF_CODES_BY_METHOD: Dict[str, Dict[str, str]] = {
    METHOD_PLOUGH: {
        SECTION_BURIAL: "PS",
        SECTION_SKIP: "SK",
        SECTION_INSUFFICIENT: "II",
    },
    METHOD_TRENCHER: {
        SECTION_BURIAL: "PB",
        SECTION_SKIP: "SK",
        SECTION_INSUFFICIENT: "II",
    },
    METHOD_MFE: {
        SECTION_BURIAL: "PB",
        SECTION_SKIP: "SK",
        SECTION_INSUFFICIENT: "II",
    },
    METHOD_INSPECTION: {
        SECTION_BURIAL: "IN",
        SECTION_SKIP: "SK",
        SECTION_INSUFFICIENT: "II",
    },
}

# Per-method section-kind display names. Insufficient Information is
# method-neutral by definition. The single source for the Plan Builder table,
# dialogs and the report (previously duplicated in both).
_SECTION_KIND_LABELS_DEFAULT: Dict[str, str] = {
    SECTION_BURIAL: "Burial section",
    SECTION_SKIP: "Skip",
    SECTION_INSUFFICIENT: "Insufficient Information",
}
_SECTION_KIND_LABELS_BY_METHOD: Dict[str, Dict[str, str]] = {
    METHOD_PLOUGH: {
        SECTION_BURIAL: "Plough",
        SECTION_SKIP: "Skip",
        SECTION_INSUFFICIENT: "Insufficient Information",
    },
    METHOD_TRENCHER: {
        SECTION_BURIAL: "PLB Section",
        SECTION_SKIP: "Skip",
        SECTION_INSUFFICIENT: "Insufficient Information",
    },
    METHOD_MFE: {
        SECTION_BURIAL: "PLB Section (MFE)",
        SECTION_SKIP: "Skip",
        SECTION_INSUFFICIENT: "Insufficient Information",
    },
    METHOD_INSPECTION: {
        SECTION_BURIAL: "Inspection Section",
        SECTION_SKIP: "Skip",
        SECTION_INSUFFICIENT: "Insufficient Information",
    },
}


def section_kind_label(kind: str, method: str = "") -> str:
    """Method-correct display name for a section kind."""
    labels = _SECTION_KIND_LABELS_BY_METHOD.get(
        normalise_method(method), _SECTION_KIND_LABELS_DEFAULT)
    return labels.get(kind or "", _SECTION_KIND_LABELS_DEFAULT.get(
        kind or "", kind or ""))


def section_ref_code(kind: str, method: str = "") -> str:
    codes = _SECTION_REF_CODES_BY_METHOD.get(normalise_method(method),
                                             _SECTION_REF_CODES_DEFAULT)
    return codes.get(kind or "", "XX")


def section_ref_legend(method: str = "", sections=None) -> str:
    """One-line legend for UI tooltips and report footnotes.

    With ``sections``, burial codes are listed for every tool type in use
    (e.g. "PS = Plough, PB = PLB Section, SK = …").
    """
    burial_methods = [normalise_method(method)]
    for section in sections or []:
        if section.get("kind") == SECTION_BURIAL:
            m = normalise_method(section.get("method") or "")
            if m and m not in burial_methods:
                burial_methods.append(m)
    parts = []
    for m in burial_methods:
        text = f"{section_ref_code(SECTION_BURIAL, m)} = {section_kind_label(SECTION_BURIAL, m)}"
        if text not in parts:
            parts.append(text)
    parts += [f"{section_ref_code(kind, method)} = {section_kind_label(kind, method)}"
              for kind in (SECTION_SKIP, SECTION_INSUFFICIENT)]
    return ", ".join(parts) + " — numbered in travel order"


def ordered_sections(sections, direction=1):
    """A display copy in travel order. Stored bounds always run low to high."""
    def sort_key(section) -> Tuple[float, float]:
        try:
            start = float(section.get("start_kp") or 0.0)
            end = float(section.get("end_kp") or 0.0)
        except (TypeError, ValueError):
            start = end = 0.0
        return (start, end)

    return sorted(sections, key=sort_key, reverse=int(direction or 1) < 0)


def section_refs(sections, direction: int = 1, method: str = "") -> Dict[str, str]:
    """Positional reference per kind in travel order. A section's UUID is its identity."""
    counters: Dict[str, int] = {}
    refs: Dict[str, str] = {}
    for section in ordered_sections(sections, direction):
        # Burial sections are coded by their own tool (PS plough, PB PLB,
        # IN inspection); skips and II by the plan default.
        section_method = method
        if section.get("kind") == SECTION_BURIAL:
            section_method = normalise_method(section.get("method") or "") or method
        code = section_ref_code(section.get("kind") or "", section_method)
        counters[code] = counters.get(code, 0) + 1
        refs[str(section.get("section_id") or "")] = \
            f"{code}-{counters[code]:02d}"
    return refs


SECTION_FIELDS: List[FieldSpec] = [
    ("section_id", "str"),
    ("plan_id", "str"),
    ("kind", "str"),                 # burial | skip | insufficient_info
    ("start_kp", "float"),
    ("end_kp", "float"),
    ("length_km", "float"),
    ("start_event_id", "str"),
    ("end_event_id", "str"),
    ("state", "str"),                # candidate | final
    ("conclusion", "str"),
    ("confidence", "str"),
    ("reason_json", "str"),
    # Per-section burial tool (bp_tool reference; "" = plan default).
    # ``method`` mirrors the assigned tool's type; generation still resolves
    # rules against the plan method until mixed-method generation lands.
    ("method", "str"),
    ("tool_id", "str"),
    ("tool_config_id", "str"),
    # Reserved for the grade roadmap (nullable, unused in v1)
    ("grade_in_m", "float"),
    ("grade_out_m", "float"),
    ("target_burial_m", "float"),
    ("skip_handling", "str"),        # "" (TBC) | recover_to_deck | midwater_transit
    ("notes", "str"),
    ("user_notes_json", "str"),      # optional named Plan Builder note columns
]

# Burial Tools registry -----------------------------------------------------
# Project-scoped (no plan_id): tools are shared by every plan in the
# GeoPackage, like the Planner's vessels. No engineering values are shipped;
# every parameter is user-entered with a source-reference field.
# ``configs_json`` holds the tool's operating configurations as a JSON list
# of dicts (see ``tools.py``): each carries a stable ``config_id`` so
# per-section assignments survive relabelling.
# ``footprint_wkt`` is a body-fixed outline in metres, CRP at the origin,
# bow/front along +Y — the frame produced by Import Ship Outline (DXF).
TOOL_FIELDS: List[FieldSpec] = [
    ("tool_id", "str"),
    ("name", "str"),
    ("tool_type", "str"),            # method id: one of METHODS (open enum)
    ("source_ref", "str"),           # document + revision the values come from
    ("configs_json", "str"),
    ("footprint_wkt", "str"),
    ("footprint_source", "str"),     # e.g. the DXF file name
    ("footprint_scale", "float"),
    ("footprint_crp_x", "float"),
    ("footprint_crp_y", "float"),
    ("footprint_rotation_deg", "float"),
    ("length_m", "float"),           # overall dimensions (optional)
    ("width_m", "float"),
    ("notes", "str"),
    ("created_utc", "str"),
    ("modified_utc", "str"),
]

# Installation Paths -------------------------------------------------------
# One current derived path result per plan.  Authoritative WKT is retained in
# the registry row so a disposable map-layer refresh can fail without losing
# the calculated result.  Fingerprints make stale state explicit.
PATH_RESULT_FIELDS: List[FieldSpec] = [
    ("path_id", "str"),
    ("plan_id", "str"),
    ("generated_utc", "str"),
    ("algorithm_version", "str"),
    ("config_json", "str"),
    ("fingerprints_json", "str"),
    ("summary_json", "str"),
    ("tool_path_wkt", "str"),
    ("barge_track_wkt", "str"),
    ("diagnostics_json", "str"),
]

# Project-scoped reusable horizontal-layback profiles.  A one-point profile
# is a constant layback; two or more points interpolate layback by water depth.
LAYBACK_PROFILE_FIELDS: List[FieldSpec] = [
    ("layback_id", "str"),
    ("name", "str"),
    ("points_json", "str"),
    ("outside_mode", "str"),         # error | hold
    ("source_ref", "str"),
    ("notes", "str"),
    ("created_utc", "str"),
    ("modified_utc", "str"),
]

# Project-scoped installation vessels.  ``footprint_wkt`` uses the same
# body-fixed frame as the burial-tool footprint (metres, CRP at the origin,
# bow along +Y) so the DXF importer and outline placement are shared.  The
# minimum turning radius is a display/check value for the generated barge
# track — it never constrains the tool-path solver.
VESSEL_FIELDS: List[FieldSpec] = [
    ("vessel_id", "str"),
    ("name", "str"),
    ("min_turn_radius_m", "float"),
    ("footprint_wkt", "str"),
    ("footprint_source", "str"),
    ("footprint_scale", "float"),
    ("footprint_crp_x", "float"),
    ("footprint_crp_y", "float"),
    ("footprint_rotation_deg", "float"),
    ("length_m", "float"),
    ("width_m", "float"),
    ("source_ref", "str"),
    ("notes", "str"),
    ("created_utc", "str"),
    ("modified_utc", "str"),
]

# Risk Profile --------------------------------------------------------------
# Feature-level hazard register: checks scan registered inputs (rocks,
# pockmarks, sandwaves, mag/sonar/linear contacts, …) for features on or
# near the route and record each interaction as a hazard with a risk level.
# Distinct from the Exclusion stack: hazards never remove burial length.
RISK_UNASSIGNED = ""
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_LEVELS: List[str] = [RISK_LOW, RISK_MEDIUM, RISK_HIGH]

RISK_LABELS: Dict[str, str] = {
    RISK_UNASSIGNED: "Unassigned",
    RISK_LOW: "Low",
    RISK_MEDIUM: "Medium",
    RISK_HIGH: "High",
}

# Severity order for aggregation ("" sorts lowest).
RISK_ORDER: Dict[str, int] = {
    RISK_UNASSIGNED: 0, RISK_LOW: 1, RISK_MEDIUM: 2, RISK_HIGH: 3,
}

HAZARD_STATUS_OPEN = "open"
HAZARD_STATUS_NOTED = "noted"
HAZARD_STATUS_ACCEPTED = "accepted"
HAZARD_STATUS_MITIGATED = "mitigated"
HAZARD_STATUSES: List[str] = [
    HAZARD_STATUS_OPEN, HAZARD_STATUS_NOTED,
    HAZARD_STATUS_ACCEPTED, HAZARD_STATUS_MITIGATED,
]
HAZARD_STATUS_LABELS: Dict[str, str] = {
    HAZARD_STATUS_OPEN: "Open",
    HAZARD_STATUS_NOTED: "Noted",
    HAZARD_STATUS_ACCEPTED: "Accepted",
    HAZARD_STATUS_MITIGATED: "Mitigated",
}

HAZARD_SOURCE_CHECK = "check"
HAZARD_SOURCE_MANUAL = "manual"

RISK_SOURCE_AUTO = "auto"
RISK_SOURCE_USER = "user"

RISK_CHECK_FIELDS: List[FieldSpec] = [
    ("check_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("name", "str"),
    ("enabled", "int"),
    ("config_json", "str"),          # input_id / distance_m / filter /
    #                                  label_attribute / band_*_m /
    #                                  default_risk / attribute /
    #                                  attribute_rules
    ("source_ref", "str"),           # document + revision the criteria follow
    ("notes", "str"),
]

HAZARD_FIELDS: List[FieldSpec] = [
    ("hazard_id", "str"),
    ("plan_id", "str"),
    ("check_id", "str"),             # "" for manual hazards
    ("feature_ref", "str"),          # source feature key (carry-over match)
    ("label", "str"),
    ("kp", "float"),
    ("end_kp", "float"),             # = kp for point interactions
    ("offset_m", "float"),           # nearest approach; 0 when crossing
    ("crossing", "int"),
    ("crossing_angle_deg", "float"),  # nullable; line crossings only
    ("lat", "float"),
    ("lon", "float"),
    ("risk", "str"),                 # effective plan risk-level ID ("" = unassigned)
    ("auto_risk", "str"),            # the check's assessment (audit)
    ("risk_source", "str"),          # auto | user
    ("status", "str"),               # open | noted | accepted | mitigated
    ("attributes_json", "str"),      # snapshot of the attributes used
    ("source", "str"),               # check | manual
    ("notes", "str"),
]

# One persisted sampling pass per plan (depth + optional cross-offset
# depths): derived data — rebuilt on demand, never change-logged.
PROFILE_FIELDS: List[FieldSpec] = [
    ("profile_id", "str"),
    ("plan_id", "str"),
    ("created_utc", "str"),
    ("params_json", "str"),          # step/cross offset/scope/fingerprints
    ("samples_json", "str"),         # kps/depths/port/stbd arrays
    ("sample_count", "int"),
]

# Ground model: soil units in the KP × depth-below-seabed plane. ``top_m``
# and ``base_m`` are depths at the start KP; the ``*_end_m`` pair (nullable)
# gives the depths at the end KP for sloping horizons. A NULL base is an
# open unit (extends downward). ``src_*`` keep the KPs exactly as delivered
# against the source document's RPL revision so the model can be
# re-referenced again from the original numbers when the route changes.
GROUND_UNIT_FIELDS: List[FieldSpec] = [
    ("unit_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("start_kp", "float"),           # on the plan's current route
    ("end_kp", "float"),
    ("top_m", "float"),              # m below seabed at start KP (0 = seabed)
    ("base_m", "float"),             # nullable: open base
    ("top_end_m", "float"),          # nullable: same as top_m
    ("base_end_m", "float"),         # nullable: same as base_m
    ("soil_class", "str"),           # code into bp_ground_class (open)
    ("description", "str"),
    ("strength", "str"),             # free text: "su 20-40 kPa", "dense"
    ("confidence", "str"),           # "" | high | medium | low
    ("source_ref", "str"),           # document + revision
    ("src_start_kp", "float"),       # nullable: KP as delivered
    ("src_end_kp", "float"),
    ("src_rpl", "str"),              # RPL revision the source KPs reference
    ("rereference_flags", "str"),    # "" | extrapolated,gap,stretched,...
    ("notes", "str"),
]

# Project-scoped numeric datasets (one variable each, e.g. CPT su): where the
# measurements came from, which layer places them along the route (read live),
# and how they are coloured. Plans choose a dataset in their params.
GROUND_DATASET_FIELDS: List[FieldSpec] = [
    ("dataset_id", "str"), ("name", "str"), ("variable", "str"), ("units", "str"),
    ("config_json", "str"), ("updated_utc", "str"), ("seq", "int"),
]

# A dataset's measurements: one row per investigation, samples as JSON.
GROUND_PROFILE_FIELDS: List[FieldSpec] = [
    ("profile_id", "str"), ("dataset_id", "str"), ("source_id", "str"), ("variable", "str"),
    ("units", "str"), ("samples_json", "str"), ("provenance_json", "str"),
]

# Cone penetration tests (schema v13), project-scoped like the numeric
# datasets: a campaign is one import (AGS files + an optional position /
# summary table, the choices made, the files' fingerprints and Input Data
# Register details); each CPT keeps its position in WGS84 (KP is measured on
# each plan's route when shown, never stored) and its readings as delivered,
# in canonical units. Derived parameters are computed when shown from the
# project's CPT settings (bp_meta "cpt_settings").
CPT_CAMPAIGN_FIELDS: List[FieldSpec] = [
    ("campaign_id", "str"),
    ("name", "str"),
    ("config_json", "str"),          # files, name rule, positions table + columns, CRS
    ("originator", "str"),
    ("revision", "str"),
    ("status", "str"),               # current | superseded
    ("received_utc", "str"),
    ("quality", "str"),              # high | moderate | low | insufficient | ""
    ("notes", "str"),
    ("imported_utc", "str"),
    ("seq", "int"),
]

CPT_FIELDS: List[FieldSpec] = [
    ("cpt_id", "str"),
    ("campaign_id", "str"),
    ("name", "str"),                 # the CPT name used for matching and display
    ("location_id", "str"),          # AGS LOCA_ID / HOLE_ID
    ("test_ref", "str"),             # AGS SCPG_TESN (blank in AGS 3)
    ("source_file", "str"),
    ("ags_version", "str"),
    ("lat", "float"),                # WGS84; NULL = no position
    ("lon", "float"),
    ("position_source", "str"),      # table | ags | ""
    ("water_depth_m", "float"),
    ("final_depth_m", "float"),      # penetration achieved
    ("max_depth_m", "float"),        # deepest reading
    ("readings", "int"),
    ("max_qc_mpa", "float"),
    ("tested", "str"),               # date/time text as delivered
    ("summary", "str"),
    ("termination", "str"),          # why the push stopped (CPTG_TERM / LOCA_TERM)
    ("layers_json", "str"),          # stratigraphy: table horizons or AGS GEOL
    ("meta_json", "str"),            # project/location/test rows, warnings, sources
    ("seq", "int"),
]

CPT_DATA_FIELDS: List[FieldSpec] = [
    ("cpt_id", "str"),
    ("campaign_id", "str"),
    ("readings_json", "str"),        # {"depth": [...], "channels": {...}, "units": {...}}
]

# Independent of AGS imports so older writers and AGS reloads preserve report links.
CPT_REPORT_FIELDS: List[FieldSpec] = [
    ("report_id", "str"), ("name", "str"), ("path", "str"), ("ags_id", "str"),
    ("lat", "float"), ("lon", "float"), ("kp", "float"),
    ("route_basis", "str"), ("route_label", "str"),
]

# Project-scoped soil-class vocabulary (colour + group per code).
GROUND_CLASS_FIELDS: List[FieldSpec] = [
    ("class_id", "str"),
    ("code", "str"),
    ("label", "str"),
    ("group", "str"),                # ground_model.GROUPS
    ("color", "str"),                # "#rrggbb"
    ("notes", "str"),
    ("seq", "int"),
]

# Burial Assessment Study register: KP ranges with a flexible, per-plan
# column set (``params_json["bas"]["columns"]``); the values ride in
# ``values_json`` keyed by column key. Provenance columns as bp_ground_unit.
BAS_ROW_FIELDS: List[FieldSpec] = [
    ("row_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("start_kp", "float"),
    ("end_kp", "float"),
    ("values_json", "str"),
    ("src_start_kp", "float"),
    ("src_end_kp", "float"),
    ("src_rpl", "str"),
    ("rereference_flags", "str"),
    ("notes", "str"),
]

# Latest analysis results per plan (one row): the Exclusions tab's resolved
# stack and the Risk Profile's per-check run records survive closing and
# reopening the project. Derived data — rebuilt by Recompute / Run checks,
# never change-logged. ``fingerprints_json`` / ``risk_json`` hold the
# currency fingerprints (see analysis_state.py) so the tabs can say which
# results are out of date instead of silently showing old bars.
ANALYSIS_FIELDS: List[FieldSpec] = [
    ("analysis_id", "str"),
    ("plan_id", "str"),
    ("run_utc", "str"),              # last Exclusions recompute/generate
    ("context_json", "str"),         # serialised ResolutionContext + nodata
    ("fingerprints_json", "str"),    # {"global": {...}, "rules": {id: fp}}
    ("message", "str"),              # the run's status line
    ("risk_json", "str"),            # {"runs": {check_id: {...}}, ...}
    ("modified_utc", "str"),
]

CHANGE_LOG_FIELDS: List[FieldSpec] = [
    ("change_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("utc", "str"),
    ("user", "str"),
    ("action", "str"),
    ("target_id", "str"),
    ("before_json", "str"),
    ("after_json", "str"),
    ("reason", "str"),
]

REGISTRY_TABLES: Dict[str, List[FieldSpec]] = {
    TABLE_META: META_FIELDS,
    TABLE_PLAN: PLAN_FIELDS,
    TABLE_INPUT: INPUT_FIELDS,
    TABLE_RULE: RULE_FIELDS,
    TABLE_GENERATION: GENERATION_FIELDS,
    TABLE_EVENT: EVENT_FIELDS,
    TABLE_SECTION: SECTION_FIELDS,
    TABLE_CHANGE_LOG: CHANGE_LOG_FIELDS,
    TABLE_PROFILE: PROFILE_FIELDS,
    TABLE_RISK_CHECK: RISK_CHECK_FIELDS,
    TABLE_HAZARD: HAZARD_FIELDS,
    TABLE_TOOL: TOOL_FIELDS,
    TABLE_PATH_RESULT: PATH_RESULT_FIELDS,
    TABLE_LAYBACK_PROFILE: LAYBACK_PROFILE_FIELDS,
    TABLE_VESSEL: VESSEL_FIELDS,
    TABLE_GROUND_UNIT: GROUND_UNIT_FIELDS,
    TABLE_GROUND_PROFILE: GROUND_PROFILE_FIELDS,
    TABLE_GROUND_DATASET: GROUND_DATASET_FIELDS,
    TABLE_GROUND_CLASS: GROUND_CLASS_FIELDS,
    TABLE_BAS_ROW: BAS_ROW_FIELDS,
    TABLE_ANALYSIS: ANALYSIS_FIELDS,
    TABLE_CPT_CAMPAIGN: CPT_CAMPAIGN_FIELDS,
    TABLE_CPT: CPT_FIELDS,
    TABLE_CPT_DATA: CPT_DATA_FIELDS,
    TABLE_CPT_REPORT: CPT_REPORT_FIELDS,
}

TABLE_KEYS: Dict[str, str] = {
    TABLE_PLAN: "plan_id",
    TABLE_INPUT: "input_id",
    TABLE_RULE: "rule_id",
    TABLE_GENERATION: "generation_id",
    TABLE_EVENT: "event_id",
    TABLE_SECTION: "section_id",
    TABLE_CHANGE_LOG: "change_id",
    TABLE_PROFILE: "profile_id",
    TABLE_RISK_CHECK: "check_id",
    TABLE_HAZARD: "hazard_id",
    # bp_tool is project-scoped: it never appears in a plan's change-log
    # payloads or rollbacks; the key is here for the store's generic upsert.
    TABLE_TOOL: "tool_id",
    TABLE_PATH_RESULT: "path_id",
    TABLE_LAYBACK_PROFILE: "layback_id",
    TABLE_VESSEL: "vessel_id",
    TABLE_GROUND_UNIT: "unit_id",
    TABLE_GROUND_PROFILE: "profile_id",
    TABLE_GROUND_DATASET: "dataset_id",
    TABLE_GROUND_CLASS: "class_id",
    TABLE_BAS_ROW: "row_id",
    TABLE_ANALYSIS: "analysis_id",
    TABLE_CPT_CAMPAIGN: "campaign_id",
    TABLE_CPT: "cpt_id",
    TABLE_CPT_DATA: "cpt_id",
    TABLE_CPT_REPORT: "report_id",
}

# Every registry table holding one plan's rows (a ``plan_id`` column), and
# what Duplicate plan does with it. The single list both ``delete_plan`` and
# ``duplicate_plan`` walk, so a new plan-keyed table cannot be forgotten by
# one of them (tests check it against REGISTRY_TABLES). "copy" rows are
# deep-copied with new ids; "fresh" rows describe the original's history or
# a derived run keyed to its ids, so the copy starts without them. Order
# matters for copying: a table comes after the tables it references (rules
# and risk checks -> inputs, sections -> events, hazards -> risk checks).
PLAN_TABLE_COPY = "copy"
PLAN_TABLE_FRESH = "fresh"
PLAN_CHILD_TABLES: Dict[str, str] = {
    TABLE_INPUT: PLAN_TABLE_COPY,
    TABLE_RULE: PLAN_TABLE_COPY,
    TABLE_GENERATION: PLAN_TABLE_FRESH,   # the original's run history
    TABLE_EVENT: PLAN_TABLE_COPY,
    TABLE_SECTION: PLAN_TABLE_COPY,
    TABLE_CHANGE_LOG: PLAN_TABLE_FRESH,   # the copy's history starts empty
    TABLE_PROFILE: PLAN_TABLE_COPY,       # derived, but expensive to resample
    TABLE_RISK_CHECK: PLAN_TABLE_COPY,
    TABLE_HAZARD: PLAN_TABLE_COPY,
    TABLE_PATH_RESULT: PLAN_TABLE_FRESH,  # derived; regenerated for the copy
    TABLE_GROUND_UNIT: PLAN_TABLE_COPY,
    TABLE_BAS_ROW: PLAN_TABLE_COPY,
    TABLE_ANALYSIS: PLAN_TABLE_FRESH,     # fingerprints keyed to the original's rules
}

# Per-plan spatial layer schemas -------------------------------------------
SECTIONS_LAYER_FIELDS: List[FieldSpec] = [
    ("section_ref", "str"),
    ("section_id", "str"),
    ("plan_id", "str"),
    ("kind", "str"),
    ("start_kp", "float"),
    ("end_kp", "float"),
    ("length_km", "float"),
    ("state", "str"),
    ("conclusion", "str"),
    ("confidence", "str"),
    ("reasons", "str"),
    ("tool", "str"),
    ("skip_handling", "str"),
    ("notes", "str"),
]

EVENTS_LAYER_FIELDS: List[FieldSpec] = [
    ("event_id", "str"),
    ("plan_id", "str"),
    ("seq", "int"),
    ("event_type", "str"),
    ("label", "str"),
    ("kp", "float"),
    ("lat", "float"),
    ("lon", "float"),
    ("depth_m", "float"),
    ("source", "str"),
    ("status", "str"),
    ("locked", "int"),
    ("notes", "str"),
]

HAZARDS_LAYER_FIELDS: List[FieldSpec] = [
    ("hazard_id", "str"),
    ("plan_id", "str"),
    ("label", "str"),
    ("check", "str"),
    ("kp", "float"),
    ("end_kp", "float"),
    ("offset_m", "float"),
    ("crossing", "int"),
    ("crossing_angle_deg", "float"),
    ("risk", "str"),
    ("risk_label", "str"),
    ("risk_score", "int"),
    ("status", "str"),
    ("source", "str"),
    ("notes", "str"),
]

TOOL_PATH_LAYER_FIELDS: List[FieldSpec] = [
    ("path_id", "str"),
    ("plan_id", "str"),
    ("mode", "str"),
    ("tool", "str"),
    ("radius_m", "float"),
    ("length_m", "float"),
    ("max_offset_m", "float"),
    ("rms_offset_m", "float"),
    ("status", "str"),
    ("generated_utc", "str"),
]

BARGE_TRACK_LAYER_FIELDS: List[FieldSpec] = [
    ("path_id", "str"),
    ("plan_id", "str"),
    ("layback", "str"),
    ("length_m", "float"),
    ("min_radius_m", "float"),
    ("status", "str"),
    ("generated_utc", "str"),
]

PATH_ISSUES_LAYER_FIELDS: List[FieldSpec] = [
    ("path_id", "str"),
    ("plan_id", "str"),
    ("control_no", "int"),
    ("kp", "float"),
    ("turn_deg", "float"),
    ("side", "str"),
    ("solution", "str"),
    ("radius_m", "float"),
    ("depth_m", "float"),
    ("miss_m", "float"),
    ("max_offset_m", "float"),
    ("depth_diff_m", "float"),
    ("status", "str"),
    ("message", "str"),
]


def plan_layer_base(plan_name: str, rev_label: str, plan_id: str) -> str:
    """Base fragment for a plan's spatial layer names.

    Includes the short plan id so two like-named plans stay distinct
    (the ``assessment_output`` convention).
    """
    parts = [sanitize_slug(plan_name or "plan")]
    if rev_label:
        parts.append(sanitize_slug(rev_label))
    parts.append((plan_id or "")[:8] or "x")
    return "bp_" + "_".join(parts)


def sections_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_sections"


def events_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_events"


def hazards_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_hazards"


def tool_path_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_tool_path"


def barge_track_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_barge_track"


def path_issues_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_path_issues"


def ground_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_ground"


def bas_layer_name(plan_name: str, rev_label: str, plan_id: str) -> str:
    return f"{plan_layer_base(plan_name, rev_label, plan_id)}_bas"


# Ground-model overlay: one route slice per run of a soil class along the
# route at a given horizon ("seabed" = topmost unit, "target" = the unit at
# the plan's target burial depth). Colour rides on the feature so the
# renderer needs no rebuild when the class registry changes.
GROUND_LAYER_FIELDS: List[FieldSpec] = [
    ("plan_id", "str"),
    ("horizon", "str"),              # seabed | target
    ("depth_m", "float"),            # probe depth below seabed
    ("start_kp", "float"),
    ("end_kp", "float"),
    ("length_km", "float"),
    ("soil_class", "str"),
    ("class_label", "str"),
    ("group", "str"),
    ("color", "str"),
    ("unit_count", "int"),           # units contributing to the run
]

# BAS overlay: one route slice per register row; the flexible columns are
# appended per plan by ``bas_model.layer_fields``.
BAS_LAYER_BASE_FIELDS: List[FieldSpec] = [
    ("row_id", "str"),
    ("plan_id", "str"),
    ("start_kp", "float"),
    ("end_kp", "float"),
    ("length_km", "float"),
]
BAS_LAYER_TAIL_FIELDS: List[FieldSpec] = [
    ("src_start_kp", "float"),
    ("src_end_kp", "float"),
    ("src_rpl", "str"),
    ("rereference_flags", "str"),
    ("notes", "str"),
]


# CPT locations: one project-wide point layer (not per plan — KP depends on
# the plan's route and is shown in the Ground Model tab instead).
CPT_LAYER_NAME = "bp_cpt_locations"
CPT_LAYER_FIELDS: List[FieldSpec] = [
    ("cpt_id", "str"),
    ("name", "str"),
    ("campaign", "str"),
    ("location_id", "str"),
    ("water_depth_m", "float"),
    ("final_depth_m", "float"),
    ("max_depth_m", "float"),
    ("readings", "int"),
    ("max_qc_mpa", "float"),
    ("tested", "str"),
    ("summary", "str"),
    ("termination", "str"),
    ("source_file", "str"),
    ("ags_version", "str"),
    ("position_source", "str"),
]


def default_gpkg_path(project_path: str, project_title: str = "", prefer_existing: bool = True) -> str:
    """Suggest the burial_plans subfolder; existing legacy defaults remain usable."""
    from ..project_storage import default_gpkg_path as storage_path

    return storage_path(project_path, project_title, "burial_plans", "burial_plans",
                        gpkg_folder_for, sanitize_slug, prefer_existing)


def format_kp(kp) -> str:
    """KP display/export format: 3 decimal places (1 m) everywhere."""
    try:
        return f"{float(kp):.3f}"
    except (TypeError, ValueError):
        return ""
