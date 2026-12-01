"""BAS intervals, depth references and tool limits used by the profile panels."""
import json
import math
import unittest

from ..burial.profile_data import PlanProfile
from ..burial.profile_guides import DepthBand, depth_band, plot_band, prediction_runs, slope_runs, surface_class_runs


class ProfileGuideTests(unittest.TestCase):
    def test_metres_bands_gaps_and_agreeing_overlaps(self):
        for value, upper, expected in (
            (0, None, (0, 0)), ("0,8 m – 1,5 m", None, (0.8, 1.5)),
            ("1.2 to 2", None, (1.2, 2)), ("1", "2 m", (1, 2)),
            ("1", "", None), ("2", "1", None), ("unknown", None, None),
            ("1.2 ft", None, None), ("-1", None, None), ("NaN", None, None),
        ):
            with self.subTest(value=value, upper=upper):
                self.assertEqual(depth_band(value, upper), DepthBand(*expected) if expected else None)
        def row(a, b, value):
            return {"start_kp": a, "end_kp": b, "values": {"depth": value}}
        rows = [row(0, 4, 1), row(3, 6, 1), row(1, 2, 2), row(6, 7, ""), row(7, 8, "2-1")]
        runs, issue = prediction_runs(rows, {"value": "depth"}, (0.5, 8))
        self.assertEqual(runs, [(0.5, 1, DepthBand(1, 1)), (2, 6, DepthBand(1, 1))])
        self.assertIn("1 km with conflicting", issue)
        self.assertIn("1 incomplete", issue)

    def test_qualified_cells_and_surface_classes(self):
        for cells, expected in (
            (("<0.5",), "< 0.5 m"), (("less than 0,5 metres",), "< 0.5 m"),
            (("≤ .5 m",), "≤ 0.5 m"), (("0.5 m or less",), "≤ 0.5 m"),
            (("between 1 and 2 metres",), "1 to 2 m"), (("1‑2",), "1 to 2 m"),
            (("0.5 - <1 m",), "0.5 ≤ depth < 1 m"), (("less than or equal to 2",), "≤ 2 m"),
            ((">2 m",), "> 2 m"), (("2+ m",), "≥ 2 m"), (("at least 2",), "≥ 2 m"),
            ((">= 1", "< 2"), "1 ≤ depth < 2 m"), (("", "<2"), "< 2 m"),
            ((">2", ""), "> 2 m"), (("2", "≥3"), None), (("<0",), None),
            (("2 to 1",), None), (("approx. 2 with rock",), None), (("2 cm",), None),
        ):
            with self.subTest(cells=cells):
                band = depth_band(*cells)
                self.assertEqual(band.label() if band else None, expected)
        rows = [{"start_kp": a, "end_kp": b, "values": {"soil": soil}} for a, b, soil in
                [(0, 2, "Fine sediment"), (1, 3, "FINE  SEDIMENT"), (2, 4, "Rock"), (5, 6, "")]]
        runs, notice = surface_class_runs(rows, "soil", (0.5, 6))
        self.assertEqual(runs, [(0.5, 2, "Fine sediment"), (3, 4, "Rock")])
        self.assertIn("1 km with conflicting surface classes", notice)

    def test_seabed_steps_substation_interval_and_survey_breaks(self):
        profile = PlanProfile(kps=list(range(8)), depths=[10, 20, 30, 40, 50, None, 60, 70],
                              source_ids=["A", "A", "A", "B", "B", "", "C", "C"])
        runs = [(0.2, 0.4, 1, 2), (0.4, 7.5, 3, 3)]
        xs, lower, upper = plot_band(runs, profile)
        self.assertEqual(xs, [0.2, 0.4, 0.4, 1, 2, 3, 3, 4, 6, 6, 7])
        self.assertEqual(lower[:5], [13, 15, 17, 23, 33])
        self.assertEqual(upper[:5], [14, 16, 17, 23, 33])
        self.assertTrue(math.isnan(lower[5]) and math.isnan(lower[8]))
        self.assertEqual(lower[-2:], [63, 73])
        self.assertEqual(plot_band(runs)[1], [1, 1, 3, 3])

    def test_manual_reverse_and_per_tool_limits(self):
        config = {"config_id": "basic", "max_upslope_deg": 8, "max_downslope_deg": 3,
                  "max_cross_tilt_deg": 5}
        plan = {"direction": -1, "scope_start_kp": 0, "scope_end_kp": 6,
                "params_json": json.dumps({"tool_id": "plough", "tool_config_id": "basic"})}
        sections = [{"kind": "burial", "start_kp": 0, "end_kp": 3},
                    {"kind": "skip", "start_kp": 3, "end_kp": 4},
                    {"kind": "burial", "start_kp": 4, "end_kp": 6, "tool_config_id": "other"}]
        tools = [{"tool_id": "plough", "configs_json": json.dumps([config, {"config_id": "other",
                                                                            "max_upslope_deg": 0}])}]
        limits = slope_runs({"slope_mode": "tool"}, plan, sections, tools)
        self.assertEqual(limits["up"], [(0, 3, -8, -8), (4, 6, 0, 0)])
        self.assertEqual(limits["down"], [(0, 3, 3, 3)])
        self.assertEqual(limits["port"], [(0, 3, -5, -5)])
        self.assertEqual(limits["starboard"], [(0, 3, 5, 5)])
        limits = slope_runs(dict(config, slope_mode="manual"), dict(plan, direction=1), [], [])
        self.assertEqual(limits["up"], [(0, 6, 8, 8)])
        self.assertEqual(limits["down"], [(0, 6, -3, -3)])
        self.assertFalse(any(slope_runs({}, plan, sections, tools).values()))
