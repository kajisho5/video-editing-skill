"""Unit tests: schema validation, time arithmetic, mapping, operation ids, graph, serialisation, contract."""
import json
import os
import unittest
from fractions import Fraction

from helpers import make_workspace, request, write_fake_media

from video_editing_skill import contract, contract_check, operations
from video_editing_skill.canonical import canonical_json, stable_hash
from video_editing_skill.errors import ERROR_CODES, EXIT_CODES, EditError
from video_editing_skill.compiler import ALLOWED_FLAGS, compile_operation, compile_project
from video_editing_skill.paths import PathPolicy
from video_editing_skill.project import EditOperation, parse_request
from video_editing_skill.timebase import Time, parse_fraction
from video_editing_skill.timeline import build_timelines


class TimeTests(unittest.TestCase):
    def test_forms_are_exact(self):
        self.assertEqual(Time.parse(0.1).value, Fraction(1, 10))
        self.assertEqual(Time.parse("1:30").value, Fraction(90))
        self.assertEqual(Time.parse("00:01:30.250").value, Fraction(3610, 40))
        self.assertEqual(Time.parse("00:01:30,250").value, Fraction(90) + Fraction(1, 4))
        self.assertEqual(Time.parse({"seconds": "2.5"}).value, Fraction(5, 2))
        self.assertEqual(Time.parse({"rational": "25/2"}).value, Fraction(25, 2))
        self.assertEqual(Time.parse({"frames": 300, "timebase": "1/30"}).value, Fraction(10))
        self.assertEqual(Time.parse({"frames": 30000, "fps": "30000/1001"}).value, Fraction(1001))

    def test_serialisation_stable(self):
        t = Time.parse({"frames": 1, "fps": "30000/1001"})
        self.assertEqual(t.to_dict(), {"seconds": "0.033367", "rational": "1001/30000"})
        self.assertEqual(Time.parse(12).tool_arg(), "12.000000")

    def test_rejects(self):
        for bad in (-1, "abc", "1:2:3:4", {"frames": -1, "fps": 30}, {"frames": 1}, True, None, [1], "1e3", float("nan"), {"rational": "1/0"}):
            with self.assertRaises(EditError, msg=repr(bad)):
                Time.parse(bad)
        with self.assertRaises(EditError):
            Time.parse(10 ** 9)

    def test_arithmetic(self):
        a, b = Time.parse("0:10"), Time.parse("0:20")
        self.assertEqual((b - a).value, Fraction(10))
        self.assertEqual(b.scale(Fraction(1, 2)).value, Fraction(10))
        self.assertTrue(a < b)
        self.assertEqual(parse_fraction("30000/1001", "x"), Fraction(30000, 1001))


class OperationParamTests(unittest.TestCase):
    def test_allowlist(self):
        with self.assertRaises(EditError) as cm:
            operations.validate_params("EXPLODE", {}, "op")
        self.assertEqual(cm.exception.code, "UNSUPPORTED_OPERATION")
        for t in ("POSITION", "REORDER", "TRANSITION"):
            with self.assertRaises(EditError) as cm:
                operations.validate_params(t, {}, "op")
            self.assertEqual(cm.exception.code, "UNSUPPORTED_OPERATION")

    def test_trim_ranges(self):
        p = operations.validate_params("TRIM", {"start": 1, "end": 2}, "op")
        self.assertEqual(p["precision"], "frame")
        for bad in ({"start": 2, "end": 1}, {"start": 1, "end": 1}, {"start": -1, "end": 1}, {"start": 1}, {"start": 1, "end": 2, "x": 1}):
            with self.assertRaises(EditError):
                operations.validate_params("TRIM", bad, "op")

    def test_filter_reaching_values_are_closed(self):
        with self.assertRaises(EditError):
            operations.validate_params("FIT", {"aspect": "16:9", "pad_color": "black:eval=1"}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("FIT", {"aspect": "16:9;drawtext=text=x"}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("OVERLAY", {"image": "l", "position": "W-w-10,'x'"}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("CONCAT", {"transition": {"type": "fade;rm", "duration": 1}}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("FIT", {"aspect": "16:9", "width": 641}, "op")

    def test_speed_bounds(self):
        self.assertEqual(operations.validate_params("SPEED", {"factor": "3/2"}, "op")["factor"], Fraction(3, 2))
        for bad in (1, 0, 5, 0.1, "x"):
            with self.assertRaises(EditError):
                operations.validate_params("SPEED", {"factor": bad}, "op")

    def test_speed_smooth(self):
        # kajisho5/video-editing-skill#13, docs/decisions.md ADR-012: SPEED.smooth -> fit.py --smooth
        p = operations.validate_params("SPEED", {"factor": "1/2", "smooth": "blend"}, "op")
        self.assertEqual(p, {"factor": Fraction(1, 2), "smooth": "blend"})
        p2 = operations.validate_params("SPEED", {"factor": "1/2", "smooth": "interpolate"}, "op")
        self.assertEqual(p2["smooth"], "interpolate")
        p3 = operations.validate_params("SPEED", {"factor": "1/2"}, "op")
        self.assertNotIn("smooth", p3)   # optional: absent means fit.py's own "none" default, unchanged behaviour
        for bad in ("none", "fast", 1, True, "Blend", ""):
            with self.assertRaises(EditError, msg=repr(bad)):
                operations.validate_params("SPEED", {"factor": "1/2", "smooth": bad}, "op")
        with self.assertRaises(EditError):   # unknown key still refused with smooth present
            operations.validate_params("SPEED", {"factor": "1/2", "smooth": "blend", "x": 1}, "op")
        # smooth is accepted (not rejected) alongside a speed-up factor too: fit.py itself only
        # ignores it there, it does not refuse it -- this Skill reproduces that, not a stricter rule
        p4 = operations.validate_params("SPEED", {"factor": "2", "smooth": "blend"}, "op")
        self.assertEqual(p4["smooth"], "blend")

    def test_overlay(self):
        p = operations.validate_params("OVERLAY", {"image": "logo", "position": {"x": -10, "y": 5}, "opacity": 0.5, "start": 0, "end": 2}, "op")
        self.assertEqual(p["position"], {"x": -10, "y": 5})
        with self.assertRaises(EditError):
            operations.validate_params("OVERLAY", {"image": "logo", "start": 2, "end": 1}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("OVERLAY", {"image": "logo", "opacity": 0}, "op")

    def test_fill_anchor(self):
        # docs/decisions.md ADR-009: FILL.anchor maps to ffmpeg-skill fit.py's --crop-x/--crop-y (0.10.0)
        p = operations.validate_params("FILL", {"aspect": "9:16", "anchor": {"x": 0, "y": 1}}, "op")
        self.assertEqual(p["anchor"], {"x": Fraction(0), "y": Fraction(1)})
        p2 = operations.validate_params("FILL", {"aspect": "9:16"}, "op")
        self.assertNotIn("anchor", p2)   # optional: absent means the engine's own centre default
        for bad in ({"x": 1.5, "y": 0}, {"x": -0.1, "y": 0}, {"x": 0}, {"x": "0", "y": 0}):
            with self.assertRaises(EditError):
                operations.validate_params("FILL", {"aspect": "9:16", "anchor": bad}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("FILL", {"aspect": "9:16", "anchor": "centre"}, "op")
        with self.assertRaises(EditError):   # FIT never crops: anchor is FILL-only
            operations.validate_params("FIT", {"aspect": "9:16", "anchor": {"x": 0, "y": 0}}, "op")

    def test_rotate(self):
        # kajisho5/video-editing-skill#11 item 1: ROTATE maps to ffmpeg-skill fit.py's --rotate / --flip
        self.assertEqual(operations.validate_params("ROTATE", {"degrees": 90}, "op"), {"degrees": 90})
        self.assertEqual(operations.validate_params("ROTATE", {"flip": "v"}, "op"), {"flip": "v"})
        self.assertEqual(operations.validate_params("ROTATE", {"degrees": 270, "flip": "h"}, "op"), {"degrees": 270, "flip": "h"})
        with self.assertRaises(EditError) as cm:   # nothing to do: fit.py itself dies the same way
            operations.validate_params("ROTATE", {}, "op")
        self.assertEqual(cm.exception.code, "INVALID_REQUEST")
        for bad in ({"degrees": 45}, {"degrees": "90"}, {"degrees": True}, {"degrees": 90.0}):
            with self.assertRaises(EditError, msg=repr(bad)):
                operations.validate_params("ROTATE", bad, "op")
        for bad in ({"flip": "horizontal"}, {"flip": 1}, {"flip": "H"}):
            with self.assertRaises(EditError, msg=repr(bad)):
                operations.validate_params("ROTATE", bad, "op")
        with self.assertRaises(EditError):   # unknown key
            operations.validate_params("ROTATE", {"degrees": 90, "width": 100}, "op")


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.ws = make_workspace(self)
        self.a = write_fake_media(os.path.join(self.ws, "in", "a.mp4"))
        self.b = write_fake_media(os.path.join(self.ws, "in", "b.mp4"), 2048)
        self.logo = write_fake_media(os.path.join(self.ws, "in", "logo.png"))
        self.policy = PathPolicy(self.ws)

    def base(self):
        return request([{"id": "A", "path": "in/a.mp4"}, {"id": "B", "path": "in/b.mp4"}, {"id": "logo", "path": "in/logo.png", "kind": "image"}],
                       [{"id": "t1", "type": "TRIM", "input": "A", "params": {"start": 1, "end": 3}},
                        {"id": "t2", "type": "TRIM", "input": "B", "params": {"start": 0, "end": 2}},
                        {"id": "c", "type": "CONCAT", "inputs": ["t1", "t2"], "params": {"transition": {"type": "fade", "duration": 0.5}}}],
                       [{"id": "final", "operation": "c", "path": "out/final.mp4"}])

    def test_parses_and_orders(self):
        p = parse_request(self.base(), self.policy)
        self.assertEqual(p.order, ["t1", "t2", "c"])
        self.assertEqual(p.operations["c"].depends_on, ["t1", "t2"])
        self.assertEqual(p.operations["c"].source_refs, ["A", "B"])
        self.assertTrue(p.operations["c"].operation_id.startswith("op_"))
        self.assertEqual(p.outputs["final"].path, os.path.join(os.path.realpath(self.ws), "out", "final.mp4"))

    def test_operation_ids_are_deterministic_and_label_free(self):
        p1 = parse_request(self.base(), self.policy)
        doc = self.base()
        # rename every label and reorder lists: identity must not move
        doc["project"]["sources"].reverse()
        doc["project"]["operations"].reverse()
        for o in doc["project"]["operations"]:
            o["id"] = "x_" + o["id"]
            if "input" in o:
                o["input"] = o["input"] if o["input"] in ("A", "B") else "x_" + o["input"]
            if "inputs" in o:
                o["inputs"] = ["x_" + i for i in o["inputs"]]
        doc["project"]["outputs"][0]["operation"] = "x_c"
        p2 = parse_request(doc, self.policy)
        self.assertEqual(p1.operations["c"].operation_id, p2.operations["x_c"].operation_id)
        self.assertEqual(p1.project_hash, p2.project_hash)
        # the same edit against different bytes is a different operation
        with open(self.a, "ab") as fh:
            fh.write(b"\1")
        p3 = parse_request(self.base(), self.policy)
        self.assertNotEqual(p1.operations["t1"].operation_id, p3.operations["t1"].operation_id)
        self.assertEqual(p1.operations["t2"].operation_id, p3.operations["t2"].operation_id)
        self.assertNotEqual(p1.operations["c"].operation_id, p3.operations["c"].operation_id)

    def test_params_change_id_time_forms_do_not(self):
        doc = self.base()
        doc["project"]["operations"][0]["params"] = {"start": "0:01", "end": {"frames": 90, "fps": 30}}
        p = parse_request(doc, self.policy)
        p0 = parse_request(self.base(), self.policy)
        self.assertEqual(p.operations["t1"].operation_id, p0.operations["t1"].operation_id)
        doc["project"]["operations"][0]["params"]["end"] = 3.001
        self.assertNotEqual(parse_request(doc, self.policy).operations["t1"].operation_id, p0.operations["t1"].operation_id)

    def test_dependency_errors(self):
        cases = [
            (lambda d: d["project"]["operations"][0].update(input="nope"), "DEPENDENCY_ERROR"),
            (lambda d: d["project"]["operations"][0].update(input="logo"), "DEPENDENCY_ERROR"),
            (lambda d: d["project"]["operations"][0].update(input="t1"), "DEPENDENCY_ERROR"),
            (lambda d: d["project"]["outputs"][0].update(operation="zzz"), "DEPENDENCY_ERROR"),
            (lambda d: d["project"]["operations"].append({"id": "orphan", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}), "DEPENDENCY_ERROR"),
            (lambda d: d["project"]["outputs"].append({"id": "dup", "operation": "c", "path": "out/final.mp4"}), "DEPENDENCY_ERROR"),
        ]
        for mutate, code in cases:
            d = self.base()
            mutate(d)
            with self.assertRaises(EditError) as cm:
                parse_request(d, self.policy)
            self.assertEqual(cm.exception.code, code, cm.exception.message)

    def test_cycle(self):
        d = self.base()
        d["project"]["operations"][0]["input"] = "c"
        d["project"]["operations"][0]["type"] = "TRIM"
        with self.assertRaises(EditError) as cm:
            parse_request(d, self.policy)
        self.assertEqual(cm.exception.details.get("reason"), "cycle")

    def test_schema_errors(self):
        cases = [
            (lambda d: d.update(schema="video-editing/request@9"), "INVALID_REQUEST"),
            (lambda d: d.update(command="rm -rf /"), "INVALID_REQUEST"),
            (lambda d: d["project"].update(argv=["ffmpeg"]), "INVALID_REQUEST"),
            (lambda d: d["project"]["operations"][0].update(filter="scale=1:1"), "INVALID_REQUEST"),
            (lambda d: d["project"]["operations"][0].update(inputs=["A"]), "INVALID_REQUEST"),
            (lambda d: d["project"]["operations"][2].update(input="t1"), "INVALID_REQUEST"),
            (lambda d: d["project"]["operations"][2].update(inputs=["t1"]), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"][0].update(id="bad id!"), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"].append({"id": "A", "path": "in/b.mp4"}), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"][0].update(kind="audio"), "INVALID_REQUEST"),
            (lambda d: d.update(options={"timeout_seconds": 0}), "INVALID_REQUEST"),
            (lambda d: d.update(options={"workspace": "/"}), "INVALID_REQUEST"),
            (lambda d: d.update(options={"segment_cache": "yes"}), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"][0].update(ai_generated={"generator": "x"}), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"][0].update(ai_generated={"generator": "x", "licence": ""}), "INVALID_REQUEST"),
            (lambda d: d["project"]["sources"][0].update(ai_generated={"generator": "x\n", "licence": "y"}), "INVALID_REQUEST"),
            (lambda d: d["project"]["operations"][0].update(type="POSITION", params={"x": 0, "y": 0}), "UNSUPPORTED_OPERATION"),
            (lambda d: d["project"]["outputs"][0].update(path="out/final.avi"), "UNSUPPORTED_FORMAT"),
            (lambda d: d["project"]["sources"][0].update(path="in/missing.mp4"), "MISSING_INPUT"),
            (lambda d: d["project"]["outputs"][0].update(path="in/a.mp4"), "PATH_NOT_ALLOWED"),
            (lambda d: d["project"]["outputs"][0].update(path="/etc/x.mp4"), "PATH_NOT_ALLOWED"),
            (lambda d: d["project"]["outputs"][0].update(path="../x.mp4"), "PATH_NOT_ALLOWED"),
            (lambda d: d["project"]["outputs"][0].update(path="out/CON.mp4"), "PATH_NOT_ALLOWED"),
            (lambda d: d["project"]["operations"][0].update(params={"start": 3, "end": 1}), "INVALID_TIME_RANGE"),
        ]
        for mutate, code in cases:
            d = self.base()
            mutate(d)
            with self.assertRaises(EditError) as cm:
                parse_request(d, self.policy)
            self.assertEqual(cm.exception.code, code, cm.exception.message)
        with self.assertRaises(EditError):
            parse_request([], self.policy)
        with self.assertRaises(EditError):
            parse_request({"schema": "video-editing/request@1", "project": "x"}, self.policy)

    def test_existing_output_needs_overwrite(self):
        write_fake_media(os.path.join(self.ws, "out", "final.mp4"))
        with self.assertRaises(EditError) as cm:
            parse_request(self.base(), self.policy)
        self.assertEqual(cm.exception.details.get("reason"), "exists")
        d = self.base()
        d["options"] = {"overwrite": True}
        parse_request(d, self.policy)

    def test_serialisation_is_stable_json(self):
        p = parse_request(self.base(), self.policy)
        d1 = canonical_json(p.to_dict())
        d2 = canonical_json(parse_request(self.base(), self.policy).to_dict())
        self.assertEqual(d1, d2)
        json.loads(d1)
        self.assertNotIn("Fraction", d1)

    def test_compiler_flags_are_typed(self):
        p = parse_request(self.base(), self.policy)
        steps = compile_project(p)
        argv = steps["c"].argv_for(["/x/1.mp4", "/x/2.mp4"], "/x/out.mp4")
        self.assertEqual(argv[:4], ["/x/1.mp4", "/x/2.mp4", "-o", "/x/out.mp4"])
        self.assertIn("--transition", argv)
        self.assertIn("fade", argv)
        self.assertNotIn("--json", argv)
        t = steps["t1"].argv_for(["/x/1.mp4"], "/x/o.mp4")
        self.assertEqual(t, ["/x/1.mp4", "-o", "/x/o.mp4", "--start", "1.000000", "--end", "3.000000", "--accurate"])

    def test_concat_passes_duration_only_with_a_transition(self):
        """A CONCAT with no transition (and a stinger one, butt-joined first) passes no --duration: join.py ignores it under
        --transition none, and ffmpeg-skill 4.26.0+ refuses it there. An xfade transition still passes its length."""
        from video_editing_skill import operations

        def argv_of(params):
            op = EditOperation("c", "CONCAT", ["A", "B"], operations.validate_params("CONCAT", params, "c"))
            return compile_operation(op).argv_for(["/x/1.mp4", "/x/2.mp4"], "/x/o.mp4")
        plain = argv_of({})
        self.assertEqual(plain[plain.index("--transition") + 1], "none")
        self.assertNotIn("--duration", plain)
        fade = argv_of({"transition": {"type": "fade", "duration": 0.5}})
        self.assertEqual(fade[fade.index("--transition") + 1], "fade")
        self.assertEqual(fade[fade.index("--duration") + 1], "0.500000")

    def test_precision_auto_is_a_copy_with_a_tolerance(self):
        """precision auto (ADR-019): cut.py's lossless mode with --tolerance 0.2, never --accurate."""
        from video_editing_skill.timebase import Time
        t = compile_operation(EditOperation("t", "TRIM", ["A"], {"start": Time.parse(2, "s"), "end": Time.parse(5, "e"), "precision": "auto"}))
        argv = t.argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertNotIn("--accurate", argv)
        self.assertEqual(argv[argv.index("--tolerance") + 1], "0.2")
        c = compile_operation(EditOperation("c", "CUT", ["A"], {"keep": [{"start": Time.parse(0, "s"), "end": Time.parse(1, "e")}], "precision": "auto"}))
        self.assertIn("--tolerance", c.argv_for(["/x/a.mp4"], "/x/o.mp4"))
        k = compile_operation(EditOperation("k", "TRIM", ["A"], {"start": Time.parse(2, "s"), "end": Time.parse(5, "e"), "precision": "keyframe"}))
        self.assertNotIn("--tolerance", k.argv_for(["/x/a.mp4"], "/x/o.mp4"))

    def test_precision_smart_is_cut_smart(self):
        """precision smart (ADR-031): cut.py --smart, never with --accurate (cut.py refuses the pair) or --tolerance."""
        from video_editing_skill.timebase import Time
        t = compile_operation(EditOperation("t", "TRIM", ["A"], {"start": Time.parse(2.5, "s"), "end": Time.parse(5, "e"), "precision": "smart"}))
        self.assertEqual(t.argv_for(["/x/a.mp4"], "/x/o.mp4"), ["/x/a.mp4", "-o", "/x/o.mp4", "--start", "2.500000", "--end", "5.000000", "--smart"])
        c = compile_operation(EditOperation("c", "CUT", ["A"], {"keep": [{"start": Time.parse(0.5, "s"), "end": Time.parse(1, "e")},
                                                                        {"start": Time.parse(3, "s"), "end": Time.parse(4.5, "e")}], "precision": "smart"}))
        argv = c.argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertIn("--smart", argv)
        self.assertNotIn("--accurate", argv)
        self.assertNotIn("--tolerance", argv)
        self.assertEqual(argv[argv.index("--segments") + 1], "0.500000-1.000000,3.000000-4.500000")
        self.assertIn("smart", ALLOWED_FLAGS["cut"])
        self.assertIn("smart", operations.PRECISIONS)
        c = contract.skill_contract()
        self.assertIn("smart", c["operations"]["TRIM"]["parameters"]["precision"])
        self.assertIn("smart", c["operations"]["CUT"]["parameters"]["precision"])
        self.assertEqual(c["smart_cut"]["request_field"], "TRIM / CUT params.precision: smart (opt-in; the default stays frame)")

    def test_rotate_compiles_to_ffmpeg_skill_fit_flags(self):
        # kajisho5/video-editing-skill#11 item 1: ROTATE -> fit.py --rotate / --flip
        params = operations.validate_params("ROTATE", {"degrees": 90, "flip": "h"}, "op")
        step = compile_operation(EditOperation("r", "ROTATE", ["A"], params))
        self.assertEqual(step.tool, "ffmpeg-skill/fit")
        argv = step.argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertEqual(argv, ["/x/a.mp4", "-o", "/x/o.mp4", "--rotate", "90", "--flip", "h"])
        degrees_only = operations.validate_params("ROTATE", {"degrees": 180}, "op")
        argv2 = compile_operation(EditOperation("r2", "ROTATE", ["A"], degrees_only)).argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertEqual(argv2, ["/x/a.mp4", "-o", "/x/o.mp4", "--rotate", "180"])
        flip_only = operations.validate_params("ROTATE", {"flip": "v"}, "op")
        argv3 = compile_operation(EditOperation("r3", "ROTATE", ["A"], flip_only)).argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertEqual(argv3, ["/x/a.mp4", "-o", "/x/o.mp4", "--flip", "v"])

    def test_fill_anchor_compiles_to_ffmpeg_skill_crop_flags(self):
        # docs/decisions.md ADR-009: FILL.anchor -> fit.py --crop-x/--crop-y (ffmpeg-skill 0.10.0)
        params = operations.validate_params("FILL", {"aspect": "9:16", "anchor": {"x": 0, "y": 1}}, "op")
        step = compile_operation(EditOperation("f", "FILL", ["A"], params))
        argv = step.argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertEqual(argv[argv.index("--fit") + 1], "crop")
        self.assertEqual(argv[argv.index("--crop-x") + 1], "0.000")
        self.assertEqual(argv[argv.index("--crop-y") + 1], "1.000")
        # no anchor given: fit.py's own centre default applies, nothing is passed
        no_anchor = operations.validate_params("FILL", {"aspect": "9:16"}, "op")
        argv2 = compile_operation(EditOperation("f2", "FILL", ["A"], no_anchor)).argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertNotIn("--crop-x", argv2)
        self.assertNotIn("--crop-y", argv2)

    def test_speed_smooth_compiles_to_ffmpeg_skill_smooth_flag(self):
        # kajisho5/video-editing-skill#13, docs/decisions.md ADR-012: SPEED.smooth -> fit.py --smooth
        from video_editing_skill.timebase import Time
        params = operations.validate_params("SPEED", {"factor": "1/2", "smooth": "blend"}, "op")
        step = compile_operation(EditOperation("s", "SPEED", ["A"], params))
        self.assertEqual(step.tool, "ffmpeg-skill/fit")
        argv = step.argv_for(["/x/a.mp4"], "/x/o.mp4", None, Time.parse(10))
        self.assertIn("--smooth", argv)
        self.assertEqual(argv[argv.index("--smooth") + 1], "blend")

        params2 = operations.validate_params("SPEED", {"factor": "1/2", "smooth": "interpolate"}, "op")
        argv2 = compile_operation(EditOperation("s2", "SPEED", ["A"], params2)).argv_for(["/x/a.mp4"], "/x/o.mp4", None, Time.parse(10))
        self.assertEqual(argv2[argv2.index("--smooth") + 1], "interpolate")

        # the constraint under test: an all-default SPEED (no smooth) must compile to the exact
        # argv it always did -- --smooth is never emitted, not even with a default-ish value
        no_smooth = operations.validate_params("SPEED", {"factor": "1/2"}, "op")
        argv3 = compile_operation(EditOperation("s3", "SPEED", ["A"], no_smooth)).argv_for(["/x/a.mp4"], "/x/o.mp4", None, Time.parse(10))
        self.assertNotIn("--smooth", argv3)
        self.assertEqual(argv3, ["/x/a.mp4", "-o", "/x/o.mp4", "--method", "speed", "--max-speed", "4", "--duration", "20.000000"])


class FreezeReverseParamTests(unittest.TestCase):
    """ADR-014: FREEZE {hold, at?} -> ffmpeg-skill freeze.py; REVERSE {} -> reverse.py."""

    def test_freeze_params(self):
        p = operations.validate_params("FREEZE", {"hold": 1.5}, "op")
        self.assertEqual((p["hold"].value, "at" in p), (Fraction(3, 2), False))
        p = operations.validate_params("FREEZE", {"hold": {"frames": 30, "fps": 30}, "at": "00:02"}, "op")
        self.assertEqual((p["hold"].value, p["at"].value), (1, 2))
        for bad, code in (({}, "INVALID_REQUEST"), ({"hold": 0}, "INVALID_TIME_RANGE"), ({"hold": {"rational": "1/1000"}}, "INVALID_TIME_RANGE"),
                          ({"hold": 601}, "INVALID_TIME_RANGE"), ({"hold": 1, "mode": "insert"}, "INVALID_REQUEST"), ({"hold": 1, "at": -1}, "INVALID_TIME_RANGE"),
                          ({"hold": True}, "INVALID_REQUEST"), ({"hold": 1, "ffmpeg": "x"}, "INVALID_REQUEST")):
            with self.assertRaises(EditError, msg=bad) as cm:
                operations.validate_params("FREEZE", bad, "op")
            self.assertEqual(cm.exception.code, code, bad)

    def test_reverse_params(self):
        self.assertEqual(operations.validate_params("REVERSE", {}, "op"), {})
        self.assertEqual(operations.validate_params("REVERSE", None, "op"), {})
        for bad in ({"audio": "drop"}, {"no_audio": True}, {"filter": "reverse"}):
            with self.assertRaises(EditError):
                operations.validate_params("REVERSE", bad, "op")

    def test_compile(self):
        at = operations.validate_params("FREEZE", {"at": 2.5, "hold": 1}, "op")
        argv = compile_operation(EditOperation("f", "FREEZE", ["A"], at)).argv_for(["/x/a.mp4"], "/x/o.mp4")
        self.assertEqual(argv, ["/x/a.mp4", "-o", "/x/o.mp4", "--at", "2.500000", "--hold", "1.000000", "--mode", "insert"])
        end = operations.validate_params("FREEZE", {"hold": 2}, "op")
        step = compile_operation(EditOperation("f", "FREEZE", ["A"], end))
        self.assertEqual((step.tool, step.argv_for(["/x/a.mp4"], "/x/o.mp4")), ("ffmpeg-skill/freeze", ["/x/a.mp4", "-o", "/x/o.mp4", "--hold", "2.000000", "--mode", "extend"]))
        step = compile_operation(EditOperation("r", "REVERSE", ["A"], {}, encoding={"crf": 20}))
        self.assertEqual((step.tool, step.argv_for(["/x/a.mp4"], "/x/o.mp4")), ("ffmpeg-skill/reverse", ["/x/a.mp4", "-o", "/x/o.mp4", "--crf", "20"]))

    def test_contract_names_no_missing_engine_tool(self):
        """Roadmap step 1: the static contract never says ffmpeg-skill lacks a tool (doctor detects it); FREEZE / REVERSE (and,
        from roadmap step 5, CROP) are operations, not gaps; video.freeze / video.reverse / video.crop are provided."""
        c = contract.skill_contract()
        self.assertEqual(sorted(u["type"] for u in c["unsupported"]), ["POSITION"])
        for u in c["unsupported"]:
            self.assertNotIn("ffmpeg-skill has no", u["reason"])
            self.assertNotIn("no tool", u["reason"])
        self.assertEqual({u["type"]: u["engine_tool"] for u in c["unsupported"]}, {"POSITION": None})
        provided = {p["id"]: p["tool_id"] for p in c["provides"]}
        self.assertEqual((provided["video.freeze"], provided["video.reverse"]), ("video-editing/freeze", "video-editing/reverse"))
        self.assertEqual((c["operations"]["FREEZE"]["tool"], c["operations"]["REVERSE"]["tool"]), ("ffmpeg-skill/freeze", "ffmpeg-skill/reverse"))
        self.assertEqual(c["engine"]["tools_optional"], ["ffmpeg-skill/freeze", "ffmpeg-skill/reverse", "ffmpeg-skill/insert", "ffmpeg-skill/crop",
                                                         "ffmpeg-skill/broll", "ffmpeg-skill/audio", "ffmpeg-skill/silence", "ffmpeg-skill/scenes",
                                                         "ffmpeg-skill/export", "ffmpeg-skill/look"])
        self.assertEqual((provided["video.crop"], c["operations"]["CROP"]["tool"]), ("video-editing/crop", "ffmpeg-skill/crop"))
        self.assertFalse(any("CROP" in n for n in c["versioning"]["next"]["0.7.0"]))
        self.assertFalse(any("FREEZE" in n or "REVERSE" in n for n in c["versioning"]["next"]["0.7.0"]))


class ImageInsertTests(unittest.TestCase):
    """ADR-015 (roadmap step 4): IMAGE_INSERT {duration, width?, height?, fps?} on one image source -> ffmpeg-skill insert.py."""

    def setUp(self):
        self.ws = make_workspace(self)
        write_fake_media(os.path.join(self.ws, "in", "a.mp4"))
        write_fake_media(os.path.join(self.ws, "in", "logo.png"))
        self.policy = PathPolicy(self.ws)

    def project(self, ops, out="c"):
        return parse_request(request([{"id": "A", "path": "in/a.mp4"}, {"id": "logo", "path": "in/logo.png", "kind": "image"}], ops,
                                     [{"id": "o", "operation": out, "path": "o.mp4"}]), self.policy)

    def test_params(self):
        p = operations.validate_params("IMAGE_INSERT", {"duration": 3}, "op")
        self.assertEqual((p["duration"].value, p["fps"], "width" in p), (3, Fraction(30), False))   # fps defaults to insert.py's 30, stated
        p = operations.validate_params("IMAGE_INSERT", {"duration": "00:02", "width": 1920, "height": 1080, "fps": "30000/1001"}, "op")
        self.assertEqual((p["duration"].value, p["width"], p["height"], p["fps"]), (2, 1920, 1080, Fraction(30000, 1001)))
        for bad, code in (({}, "INVALID_REQUEST"), ({"duration": 0}, "INVALID_TIME_RANGE"), ({"duration": 601}, "INVALID_TIME_RANGE"),
                          ({"duration": 1, "width": 641}, "INVALID_REQUEST"), ({"duration": 1, "height": 0}, "INVALID_REQUEST"),
                          ({"duration": 1, "fps": 0}, "INVALID_REQUEST"), ({"duration": 1, "zoom": "in"}, "INVALID_REQUEST"),
                          ({"duration": 1, "image": "logo"}, "INVALID_REQUEST"), ({"duration": 1, "filter": "zoompan"}, "INVALID_REQUEST")):
            with self.assertRaises(EditError, msg=bad) as cm:
                operations.validate_params("IMAGE_INSERT", bad, "op")
            self.assertEqual(cm.exception.code, code, bad)

    def test_compile(self):
        p = operations.validate_params("IMAGE_INSERT", {"duration": 2.5, "width": 640}, "op")
        step = compile_operation(EditOperation("s", "IMAGE_INSERT", ["logo"], p, encoding={"crf": 20, "preset": "fast"}))
        self.assertEqual(step.tool, "ffmpeg-skill/insert")
        self.assertEqual(step.argv_for(["/x/logo.png"], "/x/o.mp4"),
                         ["/x/logo.png", "-o", "/x/o.mp4", "--duration", "2.500000", "--width", "640", "--fps", "30", "--crf", "20", "--preset", "fast"])
        self.assertEqual(step.flags()[:2], ["--duration", "--width"])

    def test_graph_slots(self):
        p = self.project([{"id": "s", "type": "IMAGE_INSERT", "input": "logo", "params": {"duration": 1}},
                          {"id": "c", "type": "CONCAT", "inputs": ["s", "A", "s"]}])
        self.assertEqual(p.operations["c"].source_refs, ["logo", "A"])
        for ops, msg in (([{"id": "c", "type": "IMAGE_INSERT", "input": "A", "params": {"duration": 1}}], "image source"),
                         ([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}},
                           {"id": "c", "type": "IMAGE_INSERT", "input": "t", "params": {"duration": 1}}], "not an operation"),
                         ([{"id": "c", "type": "CONCAT", "inputs": ["logo", "A"]}], "IMAGE_INSERT"),
                         ([{"id": "c", "type": "IMAGE_INSERT", "inputs": ["logo"], "params": {"duration": 1}}], "exactly one")):
            with self.assertRaises(EditError, msg=ops) as cm:
                self.project(ops)
            self.assertIn(msg, cm.exception.message)

    def test_timeline_is_a_held_still(self):
        p = self.project([{"id": "s", "type": "IMAGE_INSERT", "input": "logo", "params": {"duration": {"rational": "3/2"}}},
                          {"id": "c", "type": "CONCAT", "inputs": ["s", "A"], "params": {"transition": {"type": "fade", "duration": 0.5}}}])
        clips = build_timelines(p, {"A": Time.parse(6)})
        self.assertEqual((clips["s"].duration.value, clips["c"].duration.value), (Fraction(3, 2), 7))
        segs = [x.to_dict() for x in clips["c"].segments]
        self.assertEqual([(x["source"], x["source_range"]["end"]["rational"], x["timeline_range"]["start"]["rational"], x["timeline_range"]["end"]["rational"], x["speed"])
                          for x in segs], [("logo", "0/1", "0/1", "3/2", "0/1"), ("A", "6/1", "1/1", "7/1", "1/1")])

    def test_contract(self):
        c = contract.skill_contract()
        self.assertEqual(c["operations"]["IMAGE_INSERT"]["tool"], "ffmpeg-skill/insert")
        self.assertIn({"id": "video.image_insert", "lifecycle": "EXPERIMENTAL", "tool_id": "video-editing/image_insert"}, c["provides"])
        self.assertNotIn("IMAGE_INSERT", [u["type"] for u in c["unsupported"]])
        self.assertEqual(c["media_compatibility"]["IMAGE_INSERT"]["requires"], {"video": False, "audio": False, "image": True})
        self.assertIn("ffmpeg-skill/insert", c["engine"]["tools_optional"])
        self.assertEqual(c["engine"]["version_range"], ">=0.10.0")   # gated on the tool, not by raising the floor
        self.assertFalse(any("IMAGE_INSERT" in n for n in c["versioning"]["next"]["0.7.0"]))


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.ws = make_workspace(self)
        write_fake_media(os.path.join(self.ws, "in", "a.mp4"))
        write_fake_media(os.path.join(self.ws, "in", "b.mp4"))
        self.policy = PathPolicy(self.ws)

    def project(self, ops, out="c"):
        return parse_request(request([{"id": "A", "path": "in/a.mp4"}, {"id": "B", "path": "in/b.mp4"}], ops,
                                     [{"id": "o", "operation": out, "path": "o.mp4"}]), self.policy)

    def test_source_timeline_mapping(self):
        p = self.project([{"id": "t1", "type": "TRIM", "input": "A", "params": {"start": 10, "end": 20}},
                          {"id": "s", "type": "SPEED", "input": "t1", "params": {"factor": 2}},
                          {"id": "t2", "type": "CUT", "input": "B", "params": {"keep": [{"start": 4, "end": 5}, {"start": 1, "end": 2}]}},
                          {"id": "c", "type": "CONCAT", "inputs": ["s", "t2"], "params": {"transition": {"type": "fade", "duration": 1}}}])
        clips = build_timelines(p, {"A": Time.parse(60), "B": Time.parse(30)})
        self.assertEqual(clips["t1"].duration.value, 10)
        self.assertEqual(clips["s"].duration.value, 5)
        self.assertEqual(clips["t2"].duration.value, 2)
        c = clips["c"]
        self.assertEqual(c.duration.value, 5 + 2 - 1)
        segs = [s.to_dict() for s in c.segments]
        self.assertEqual(segs[0]["source"], "A")
        self.assertEqual(segs[0]["source_range"]["start"]["rational"], "10/1")
        self.assertEqual(segs[0]["source_range"]["end"]["rational"], "20/1")
        self.assertEqual(segs[0]["timeline_range"], {"start": Time.parse(0).to_dict(), "end": Time.parse(5).to_dict()})
        self.assertEqual(segs[0]["speed"], "2/1")
        # second clip starts 1 s early because of the transition; its keep order is preserved (4-5 before 1-2)
        self.assertEqual(segs[1]["source_range"]["start"]["rational"], "4/1")
        self.assertEqual(segs[1]["timeline_range"]["start"]["rational"], "4/1")
        self.assertEqual(segs[2]["source_range"]["start"]["rational"], "1/1")
        self.assertEqual(segs[2]["timeline_range"]["start"]["rational"], "5/1")
        self.assertEqual(segs[2]["timeline_range"]["end"]["rational"], "6/1")

    def test_trim_of_sped_clip_maps_back_to_source(self):
        p = self.project([{"id": "s", "type": "SPEED", "input": "A", "params": {"factor": "1/2"}},
                          {"id": "t", "type": "TRIM", "input": "s", "params": {"start": 4, "end": 6}},
                          {"id": "c", "type": "CONCAT", "inputs": ["t", "B"], "params": {}}])
        clips = build_timelines(p, {"A": Time.parse(10), "B": Time.parse(3)})
        seg = clips["t"].segments[0].to_dict()
        # slowed 2x: timeline 4..6 of the slowed clip is source 2..3
        self.assertEqual(seg["source_range"]["start"]["rational"], "2/1")
        self.assertEqual(seg["source_range"]["end"]["rational"], "3/1")
        self.assertEqual(clips["c"].duration.value, 5)

    def test_freeze_splits_and_holds(self):
        """FREEZE at t: [0, t) as before, a speed-0 segment holding the source instant at t for the hold, the rest later by hold."""
        p = self.project([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 10, "end": 20}},
                          {"id": "c", "type": "FREEZE", "input": "t", "params": {"at": 4, "hold": {"rational": "3/2"}}}])
        clips = build_timelines(p, {"A": Time.parse(60)})
        self.assertEqual(clips["c"].duration.value, Fraction(23, 2))
        segs = [s.to_dict() for s in clips["c"].segments]
        rng = [(s["source_range"]["start"]["rational"], s["source_range"]["end"]["rational"], s["timeline_range"]["start"]["rational"],
                s["timeline_range"]["end"]["rational"], s["speed"]) for s in segs]
        self.assertEqual(rng, [("10/1", "14/1", "0/1", "4/1", "1/1"), ("14/1", "14/1", "4/1", "11/2", "0/1"), ("14/1", "20/1", "11/2", "23/2", "1/1")])

    def test_freeze_without_at_holds_the_last_frame(self):
        p = self.project([{"id": "c", "type": "FREEZE", "input": "A", "params": {"hold": 2}}])
        clips = build_timelines(p, {"A": Time.parse(6)})
        self.assertEqual(clips["c"].duration.value, 8)
        last = clips["c"].segments[-1].to_dict()
        self.assertEqual((last["source_range"]["start"]["rational"], last["timeline_range"]["start"]["rational"], last["speed"]), ("6/1", "6/1", "0/1"))
        p = self.project([{"id": "c", "type": "FREEZE", "input": "A", "params": {"at": 0, "hold": 1}}])
        first = build_timelines(p, {"A": Time.parse(6)})["c"].segments[0].to_dict()
        self.assertEqual((first["source_range"]["start"]["rational"], first["timeline_range"]["end"]["rational"], first["speed"]), ("0/1", "1/1", "0/1"))

    def test_reverse_mirrors_the_mapping(self):
        """REVERSE: segments in reverse order, each mirrored and reported reversed (ascending source_range, positive speed)."""
        p = self.project([{"id": "k", "type": "CUT", "input": "A", "params": {"keep": [{"start": 1, "end": 3}, {"start": 10, "end": 11}]}},
                          {"id": "c", "type": "REVERSE", "input": "k", "params": {}},
                          {"id": "t", "type": "TRIM", "input": "c", "params": {"start": 0.5, "end": 2}}], out="t")
        clips = build_timelines(p, {"A": Time.parse(60)})
        self.assertEqual(clips["c"].duration.value, 3)
        rng = [(s["source_range"]["start"]["rational"], s["source_range"]["end"]["rational"], s["timeline_range"]["start"]["rational"],
                s["timeline_range"]["end"]["rational"], s["speed"]) for s in (x.to_dict() for x in clips["c"].segments)]
        self.assertEqual(rng, [("10/1", "11/1", "0/1", "1/1", "1/1"), ("1/1", "3/1", "1/1", "3/1", "1/1")])
        self.assertTrue(all(x.to_dict()["reversed"] for x in clips["c"].segments))
        # a TRIM downstream maps back through the reversal: timeline 0.5..2 of the reversed clip is source 10.5..10 then 3..2
        rng = [(s["source_range"]["start"]["rational"], s["source_range"]["end"]["rational"], s.get("reversed")) for s in (x.to_dict() for x in clips["t"].segments)]
        self.assertEqual(rng, [("10/1", "21/2", True), ("2/1", "3/1", True)])
        # reversing twice plays forwards again
        p = self.project([{"id": "r1", "type": "REVERSE", "input": "A", "params": {}}, {"id": "c", "type": "REVERSE", "input": "r1", "params": {}}])
        seg = build_timelines(p, {"A": Time.parse(6)})["c"].segments[0].to_dict()
        self.assertEqual((seg["source_range"]["start"]["rational"], seg["source_range"]["end"]["rational"], seg["speed"], "reversed" in seg), ("0/1", "6/1", "1/1", False))

    def test_unknown_durations_are_not_guessed(self):
        p = self.project([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}])
        clips = build_timelines(p, {"A": None, "B": Time.parse(3)})
        d = clips["c"].to_dict()
        self.assertFalse(d["duration_known"])
        self.assertIsNone(d["duration"])
        self.assertNotIn("timeline_range", d["tracks"][0]["segments"][0])


class ContractTests(unittest.TestCase):
    def test_contract_consistent_with_code(self):
        c = contract.skill_contract()
        self.assertEqual(sorted(c["operations"]), sorted(operations.OPERATIONS))
        declared = {x["capability"] for x in c["capabilities"]}
        for spec in operations.OPERATIONS.values():
            self.assertIn(spec["capability"], declared)
        for u in c["unsupported"]:
            self.assertNotIn(u["capability"], declared)
            self.assertEqual(u["status"], "NOT_IMPLEMENTED")
        self.assertEqual(set(c["errors"]["codes"]), set(ERROR_CODES))
        self.assertEqual(c["errors"]["exit_codes"], EXIT_CODES)
        self.assertFalse(c["execution"]["shell"])
        self.assertFalse(c["execution"]["raw_ffmpeg_arguments"])
        for t in c["tools"]:
            for k in ("tool_id", "skill_id", "version", "description", "required_capabilities", "inputs", "produces_output", "deterministic", "result_keys"):
                self.assertIn(k, t)
            self.assertEqual(t["tool_id"].split("/")[0], c["skill_id"])
        json.dumps(c)
        self.assertEqual(stable_hash(c), stable_hash(contract.skill_contract()))
        # two independent version axes (docs/decisions.md ADR-007): skill release version, and
        # contract_version, which changes only when a pinned block changes in a breaking way
        self.assertEqual(c["contract_version"], contract.CONTRACT_VERSION)
        self.assertIn("contract_version", contract.PINNED_BLOCKS)
        self.assertNotIn("version", contract.PINNED_BLOCKS)
        self.assertEqual(c["versioning"]["contract_version"], contract.CONTRACT_VERSION)
        # dependencies (docs/decisions.md ADR-008): the ffmpeg-skill range this Skill already enforces at runtime
        self.assertEqual(c["dependencies"], [{"skill_id": "ffmpeg-skill", "version_range": contract.ffmpeg_skill_version_range()}])
        self.assertEqual(c["dependencies"][0]["version_range"], c["engine"]["version_range"])
        self.assertNotIn("dependencies", contract.PINNED_BLOCKS)

    def test_implementation_matches_contract_and_golden(self):
        self.assertEqual(contract_check.verify_implementation(), [])
        golden = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "contract", "contract.json")
        with open(golden, encoding="utf-8") as fh:
            saved = json.load(fh)
        rep = contract_check.run_check(saved)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["drift"]["status"], "ok", rep["drift"])

    def test_drift_is_detected(self):
        live = contract.skill_contract()
        for mutate, expect in (
            (lambda d: d["tools"][0].update(required_capabilities=["ffmpeg"]), "required_capabilities changed"),
            (lambda d: d["tools"][0].update(result_keys=["x"]), "result_keys changed"),
            (lambda d: d["tools"][0].update(produces_output=False), "produces_output changed"),
            (lambda d: d["tools"].pop(), "tool added"),
            (lambda d: d["tools"].append({"tool_id": "video-editing/position"}), "tool removed"),
            (lambda d: d.update(contract_version="9.9"), "pinned block contract_version changed"),
            (lambda d: d.update(skill_id="other"), "skill_id changed"),
            (lambda d: d["errors"]["exit_codes"].update(TOOL_ERROR=99), "errors (codes / exit codes / retryable) changed"),
            (lambda d: d["unsupported"].pop(), "unsupported list changed"),
            (lambda d: d["operations"].pop("TRIM"), "operations (types / parameters) changed"),
        ):
            saved = json.loads(json.dumps(live))
            mutate(saved)
            rep = contract_check.check_saved(saved, live)
            self.assertEqual(rep["status"], "drift", expect)
            self.assertTrue(any(expect in p for p in rep["problems"]), (expect, rep["problems"]))
        # the skill's own release version is a separate axis (docs/decisions.md ADR-007) and may
        # move without being a breaking contract change: it is drift, but additive, not a problem
        saved = json.loads(json.dumps(live))
        saved["version"] = "9.9.9"
        rep = contract_check.check_saved(saved, live)
        self.assertEqual(rep["status"], "drift")
        self.assertEqual(rep["compatibility"], "additive")
        self.assertEqual(rep["problems"], [])
        self.assertTrue(any("version" in a for a in rep["additions"]), rep["additions"])
        self.assertEqual(contract_check.check_saved("junk", live)["status"], "drift")
        # a contract that lies about the implementation is caught too
        lying = json.loads(json.dumps(live))
        lying["capabilities"].append({"capability": "video.position", "operations": ["POSITION"], "tool": "x"})
        self.assertTrue(any("capabilities differ" in p for p in contract_check.verify_implementation(lying)))
        lying = json.loads(json.dumps(live))
        lying["operations"]["POSITION"] = {}
        self.assertTrue(any("allowlist" in p for p in contract_check.verify_implementation(lying)))
        lying = json.loads(json.dumps(live))
        lying["execution"]["shell"] = True
        self.assertTrue(any("execution.shell" in p for p in contract_check.verify_implementation(lying)))

    def test_error_exit_codes_unique(self):
        self.assertEqual(len(set(EXIT_CODES.values())), len(EXIT_CODES))
        self.assertEqual(EXIT_CODES["CANCELLED"], 130)
        e = EditError("TOOL_ERROR", "x")
        self.assertTrue(e.retryable)
        self.assertEqual(e.envelope()["ok"], False)
        with self.assertRaises(ValueError):
            EditError("NOPE", "x")


if __name__ == "__main__":
    unittest.main()


class ExecutorHarness(unittest.TestCase):
    """An Executor fed probe documents directly (no engine), for media / normalization / validation tests."""

    def setUp(self):
        self.ws = make_workspace(self)
        self.a = write_fake_media(os.path.join(self.ws, "in", "a.mp4"))
        self.b = write_fake_media(os.path.join(self.ws, "in", "b.mp4"), 2048)
        self.logo = write_fake_media(os.path.join(self.ws, "in", "logo.png"))
        self.policy = PathPolicy(self.ws)

    @staticmethod
    def probe(width=640, height=360, fps=30.0, audio=True, duration=6.0):
        return {"duration": duration, "video": {"codec": "h264", "width": width, "height": height, "fps": fps},
                "audio": {"codec": "aac", "channels": 2} if audio else None}

    def executor(self, ops, outputs=None, probes=None):
        from video_editing_skill.executor import Executor
        from video_editing_skill.ffmpeg_skill import FfmpegSkill
        doc = request([{"id": "A", "path": "in/a.mp4"}, {"id": "B", "path": "in/b.mp4"}, {"id": "logo", "path": "in/logo.png", "kind": "image"}],
                      ops, outputs or [{"id": "o", "operation": ops[-1]["id"], "path": "out/o.mp4"}])
        project = parse_request(doc, self.policy)
        ex = Executor(project, FfmpegSkill(self.ws, "0.9.0", ["probe", "cut", "join", "fit", "overlay"]), {"ffmpeg": "6", "ffprobe": "6"},
                      engine_doctor={"ffmpeg": "6", "ffprobe": "6", "ok": True, "missing": [], "available": ["ffmpeg", "ffprobe", "encoder:libx264", "encoder:aac", "filter:xfade", "filter:acrossfade"]})
        ex.source_probes = probes or {"A": self.probe(), "B": self.probe(1280, 720, 25.0), "logo": {"duration": None, "video": {"codec": "png", "width": 120, "height": 40}, "audio": None}}
        ex.durations = {r: Time.from_float(float(p["duration"])) for r, p in ex.source_probes.items() if p.get("duration")}
        ex.clips = build_timelines(project, ex.durations)
        return ex

    def sources_(self):
        return [{"id": "A", "path": "in/a.mp4"}, {"id": "B", "path": "in/b.mp4"}, {"id": "logo", "path": "in/logo.png", "kind": "image"}]


class MediaAndValidationTests(ExecutorHarness):
    """operations.MEDIA (media compatibility) and the executor's profile derivation / pre-execution refusals."""

    def test_media_table_matches_operations_and_contract(self):
        self.assertEqual(set(operations.MEDIA), set(operations.OPERATIONS))
        for t, m in operations.MEDIA.items():
            self.assertEqual(m["requires"]["video"], t != "IMAGE_INSERT", t)   # IMAGE_INSERT's only input is a still (ADR-015)
            self.assertEqual(m["requires"]["image"], t in ("OVERLAY", "IMAGE_INSERT"), t)
            self.assertFalse(m["requires"]["audio"], "no operation needs audio (ffmpeg-skill >=0.10.0 bounds OVERLAY's looped-image composite with -t, not audio-dependent -shortest)")
        c = contract.skill_contract()
        self.assertEqual(c["media_compatibility"], operations.media_compatibility())
        for t in c["tools"]:
            self.assertEqual(t["media"]["requires"], operations.MEDIA[t["operation_type"]]["requires"])
        # additive blocks live outside the pinned ones (agents compare the pinned blocks verbatim)
        for k in ("media_compatibility", "graph", "validation", "doctor_shape", "versioning"):
            self.assertIn(k, c)
            self.assertNotIn(k, contract.PINNED_BLOCKS)
        self.assertEqual(tuple(c["versioning"]["pinned_blocks"]), contract.PINNED_BLOCKS)
        self.assertEqual(sorted(c["graph"]["forbidden_keys"]), sorted(operations.FORBIDDEN_KEYS))

    def test_profiles_are_observed_or_derived_never_guessed(self):
        ex = self.executor([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 2}},
                            {"id": "c", "type": "CONCAT", "inputs": ["t", "B"], "params": {"width": 640, "height": 360, "fps": 30}},
                            {"id": "f", "type": "FIT", "input": "c", "params": {"aspect": "1:1"}},
                            {"id": "r", "type": "RESIZE", "input": "f", "params": {"width": 320}}])
        self.assertEqual(ex.profile("A")["provenance"], "OBSERVED")
        self.assertEqual((ex.profile("t")["width"], ex.profile("t")["audio"], ex.profile("t")["provenance"]), (640, True, "EXPECTED"))
        self.assertEqual((ex.profile("c")["width"], ex.profile("c")["height"], ex.profile("c")["fps"]), (640, 360, 30.0))
        self.assertEqual((ex.profile("f")["width"], ex.profile("f")["height"]), (640, 640), "FIT 1:1 without a width keeps the source width (fit.py rule)")
        self.assertEqual((ex.profile("r")["width"], ex.profile("r")["height"]), (320, 320), "RESIZE keeps the (now square) aspect: 320 x even(320 * 640 / 640)")
        # CONCAT audio: any input with audio -> audio; none -> none; unknown stays unknown
        ex2 = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}],
                            probes={"A": self.probe(audio=False), "B": self.probe(audio=False), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertIs(ex2.profile("c")["audio"], False)
        ex3 = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}],
                            probes={"A": self.probe(audio=False), "B": self.probe(audio=True), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertIs(ex3.profile("c")["audio"], True)

    def test_overlay_on_audio_less_input_is_allowed(self):
        """ffmpeg-skill >=0.10.0's overlay.py bounds a looped-image overlay with an explicit -t instead of
        -shortest, so OVERLAY no longer needs an audio stream to terminate correctly (ADR-009)."""
        ex = self.executor([{"id": "o", "type": "OVERLAY", "input": "A", "params": {"image": "logo"}}],
                           probes={"A": self.probe(audio=False), "B": self.probe(), "logo": {"duration": None, "video": {"width": 120, "height": 40}, "audio": None}})
        ex._check_media()
        # through an upstream operation too (a TRIM keeps the input's audio profile)
        ex = self.executor([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}, {"id": "o", "type": "OVERLAY", "input": "t", "params": {"image": "logo"}}],
                           probes={"A": self.probe(audio=False), "B": self.probe(), "logo": {"duration": None, "video": {"width": 120, "height": 40}, "audio": None}})
        ex._check_media()

    def test_engine_gaps_are_refused_before_execution(self):
        ex = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}])
        ex.engine_doctor["available"] = ["ffmpeg", "ffprobe", "encoder:libx264", "encoder:aac"]
        with self.assertRaises(EditError) as cm:
            ex._check_engine()
        self.assertEqual((cm.exception.code, cm.exception.retryable, cm.exception.details["missing"]), ("TOOL_ERROR", False, ["filter:xfade", "filter:acrossfade"]))
        ex.skill.tools.remove("join")
        with self.assertRaises(EditError) as cm:
            ex._check_engine()
        self.assertEqual(cm.exception.details["missing"], ["tool:ffmpeg-skill/join"])

    def test_output_validation_rules(self):
        ex = self.executor([{"id": "r", "type": "RESIZE", "input": "A", "params": {"width": 320, "fps": 25}}])
        op = ex.project.operations["r"]
        ex._validate_media(op, self.probe(320, 180, 25.0), "x")
        for bad, reason in ((self.probe(300, 180, 25.0), "frame_size"), (self.probe(320, 180, 30.0), "fps"), (self.probe(320, 180, 25.0, audio=False), "audio_lost")):
            with self.assertRaises(EditError) as cm:
                ex._validate_media(op, bad, "x")
            self.assertEqual((cm.exception.code, cm.exception.details["reason"]), ("VALIDATION_ERROR", reason))
        ex = self.executor([{"id": "f", "type": "FILL", "input": "A", "params": {"aspect": "1:1"}}])
        ex._validate_media(ex.project.operations["f"], self.probe(640, 640), "x")   # fit.py: width kept, height = even(640 / 1)
        with self.assertRaises(EditError) as cm:
            ex._validate_media(ex.project.operations["f"], self.probe(360, 360), "x")
        self.assertEqual(cm.exception.details["reason"], "frame_size")
        ex = self.executor([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}])
        with self.assertRaises(EditError) as cm:
            ex._validate_media(ex.project.operations["t"], self.probe(1280, 720), "x")
        self.assertEqual(cm.exception.details["reason"], "frame_size")


class ResponseCheckTests(unittest.TestCase):
    """The response self-check refuses every malformed success document the contract forbids."""

    def good_run(self):
        rec = {"operation": "t", "operation_id": "op_" + "a" * 16, "type": "TRIM", "capability": "video.trim", "status": "completed", "skill": "video-editing",
               "skill_version": contract.VERSION, "tool": "ffmpeg-skill/cut", "tool_versions": {"ffmpeg-skill": "0.9.0"}, "idempotency_key": "k" * 64,
               "parameters": {}, "inputs": [], "output": {"path": "/w/x.mp4", "sha256": "b" * 64}, "probe": {"video": {"width": 1, "height": 1}},
               "commands": ["ffmpeg -i x"], "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "seconds": 1.0, "provenance": "OBSERVED"}
        tl = {"duration_known": True, "duration": {"seconds": "1.000000", "rational": "1/1"},
              "tracks": [{"id": "V1", "kind": "video", "segments": [{"source": "A", "source_range": {"start": {"seconds": "0.000000", "rational": "0/1"}, "end": {"seconds": "1.000000", "rational": "1/1"}},
                                                                     "timeline_range": {"start": {"seconds": "0.000000", "rational": "0/1"}, "end": {"seconds": "1.000000", "rational": "1/1"}}, "speed": "1/1"}]}]}
        out = {"id": "o", "operation": "t", "path": "/w/out/o.mp4", "delivered": True, "sha256": "c" * 64, "size": 10, "container": ".mp4", "reused": False,
               "operation_id": "op_" + "a" * 16, "timeline": tl,
               "observation": {"kind": "media.probe", "provenance": "OBSERVED", "source": "ffmpeg-skill/probe@0.9.0", "data": {"video": {"width": 1, "height": 1}}}}
        return {"ok": True, "schema": "video-editing/response@1", "skill": {"id": "video-editing", "version": contract.VERSION}, "status": "completed", "command": "run",
                "engine": {"ffmpeg-skill": "0.9.0"}, "project": {}, "warnings": [],
                "execution": {"status": "completed", "started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "work_dir": "/w", "engine": {},
                              "reused": False, "request_sha256": "d" * 64, "sources": [{"id": "A", "kind": "video", "observation": None}], "operations": [rec], "outputs": [out]}}

    def test_good_documents_pass(self):
        from video_editing_skill.response import check_response
        self.assertEqual(check_response(self.good_run(), "run"), [])
        self.assertEqual(check_response({"ok": False, "error": {"code": "TOOL_ERROR", "message": "x", "retryable": True, "details": {}}}), [])
        self.assertEqual(check_response({"ok": True, "schema": "video-editing/response@1", "skill": {"id": "video-editing", "version": contract.VERSION},
                                         "status": "valid", "command": "validate", "project": {}, "warnings": []}, "validate"), [])

    def test_malformed_success_documents_are_refused(self):
        import copy
        from video_editing_skill.response import check_response
        cases = {
            "exit-0 without delivery": lambda d: d["execution"]["outputs"][0].update(delivered=False),
            "missing sha256": lambda d: d["execution"]["outputs"][0].pop("sha256"),
            "bad sha256": lambda d: d["execution"]["outputs"][0].update(sha256="zz"),
            "empty output": lambda d: d["execution"]["outputs"][0].update(size=0),
            "no timeline": lambda d: d["execution"]["outputs"][0].update(timeline=None),
            "timeline without tracks": lambda d: d["execution"]["outputs"][0]["timeline"].update(tracks=[]),
            "duration unknown but given": lambda d: d["execution"]["outputs"][0]["timeline"].update(duration_known=False),
            "inferred observation": lambda d: d["execution"]["outputs"][0]["observation"].update(provenance="INFERRED"),
            "foreign observation source": lambda d: d["execution"]["outputs"][0]["observation"].update(source="ai:model"),
            "observation without video": lambda d: d["execution"]["outputs"][0]["observation"].update(data={}),
            "no outputs": lambda d: d["execution"].update(outputs=[]),
            "no operations": lambda d: d["execution"].update(operations=[]),
            "failed record in a success": lambda d: d["execution"]["operations"][0].update(status="failed", error={"code": "TOOL_ERROR"}),
            "record without commands": lambda d: d["execution"]["operations"][0].update(commands="ffmpeg"),
            "record tool not ffmpeg-skill": lambda d: d["execution"]["operations"][0].update(tool="ffmpeg"),
            "record without OBSERVED probe": lambda d: d["execution"]["operations"][0].update(provenance=None),
            "status reused with completed records": lambda d: (d.update(status="reused"), d["execution"].update(status="reused", reused=True)),
            "status disagrees with execution": lambda d: d.update(status="reused"),
            "wrong schema": lambda d: d.update(schema="video-editing/response@2"),
            "wrong skill": lambda d: d.update(skill={"id": "other", "version": "1"}),
            "unknown status": lambda d: (d.update(status="done"), d["execution"].update(status="done")),
            "plan schema on run": lambda d: d.update(schema="video-editing/plan@1"),
            "sources not a list": lambda d: d["execution"].update(sources=None),
            "bad request hash": lambda d: d["execution"].update(request_sha256="nope"),
        }
        for name, mutate in cases.items():
            d = copy.deepcopy(self.good_run())
            mutate(d)
            self.assertNotEqual(check_response(d, "run"), [], name)
        self.assertNotEqual(check_response({"ok": False, "error": {"code": "NOPE", "message": "x", "retryable": True, "details": {}}}), [])
        self.assertNotEqual(check_response({"ok": False, "error": {"code": "TOOL_ERROR", "message": "", "retryable": "yes", "details": {}}}), [])
        self.assertNotEqual(check_response({"ok": "true"}), [])
        self.assertNotEqual(check_response([]), [])


class DriftClassificationTests(unittest.TestCase):
    def test_additive_versus_breaking(self):
        live = contract.skill_contract()
        saved = json.loads(json.dumps(live))
        saved.pop("media_compatibility")                # the live contract gained a block: additive
        saved["tools"][0].pop("media")
        rep = contract_check.check_saved(saved, live)
        self.assertEqual((rep["status"], rep["compatibility"], rep["problems"]), ("drift", "additive", []))
        self.assertIn("top-level key added: media_compatibility", rep["additions"])
        saved = json.loads(json.dumps(live))
        saved["operations"]["TRIM"]["parameters"]["fade"] = "x"   # a pinned block differs: breaking
        rep = contract_check.check_saved(saved, live)
        self.assertEqual((rep["status"], rep["compatibility"]), ("drift", "breaking"))
        self.assertIn("pinned block operations changed", rep["problems"])
        saved = json.loads(json.dumps(live))
        saved["extra_saved_only"] = 1                              # the live contract lost a block: breaking
        rep = contract_check.check_saved(saved, live)
        self.assertEqual(rep["compatibility"], "breaking")
        run = contract_check.run_check(saved)
        self.assertFalse(run["ok"])
        self.assertTrue(any(p.startswith("[breaking]") for p in run["drift"]["problems"]))
        self.assertEqual(contract_check.check_saved(json.loads(json.dumps(live)), live)["status"], "ok")


class DoctorAvailabilityTests(unittest.TestCase):
    """doctor never reports an operation AVAILABLE unless its tool and every capability it needs are present."""

    def test_operation_availability(self):
        from video_editing_skill.doctor import operation_availability
        from video_editing_skill.ffmpeg_skill import FfmpegSkill
        full = {"ffmpeg": "6", "ffprobe": "6", "ok": True, "missing": [], "available": ["ffmpeg", "ffprobe", "encoder:libx264", "encoder:aac", "filter:xfade", "filter:acrossfade"]}
        skill = FfmpegSkill("/x", "0.10.0", ["probe", "cut", "join", "fit", "overlay", "freeze", "reverse", "insert", "crop"])
        rows = {r["type"]: r for r in operation_availability(skill, full)}
        self.assertEqual(sorted(rows), sorted(operations.OPERATIONS))
        self.assertTrue(all(r["status"] == "AVAILABLE" and r["missing"] == [] for r in rows.values()), rows)
        self.assertEqual(rows["CONCAT"]["tool_id"], "video-editing/concat")
        no_xfade = dict(full, available=[a for a in full["available"] if "xfade" not in a], missing=["filter:xfade", "filter:acrossfade"])
        rows = {r["type"]: r for r in operation_availability(skill, no_xfade)}
        self.assertEqual((rows["CONCAT"]["status"], rows["CONCAT"]["missing"]), ("MISSING", ["filter:xfade", "filter:acrossfade"]))
        self.assertEqual(rows["TRIM"]["status"], "AVAILABLE")
        rows = {r["type"]: r for r in operation_availability(FfmpegSkill("/x", "0.10.0", ["probe", "cut"]), full)}
        self.assertEqual(rows["OVERLAY"]["missing"], ["tool:ffmpeg-skill/overlay"])
        # no version ceiling (ADR-013): a newer release is judged by what it offers; only the 0.10.0 floor is a version check
        for newer in ("1.2.0", "2.10.3"):
            rows = {r["type"]: r for r in operation_availability(FfmpegSkill("/x", newer, ["probe", "cut", "join", "fit", "overlay", "freeze", "reverse", "insert", "crop"]), full)}
            self.assertTrue(all(r["status"] == "AVAILABLE" for r in rows.values()), rows)
        # a checkout without the optional tools (ffmpeg-skill 0.11.0 has no freeze.py): only the types they execute are MISSING
        rows = {r["type"]: r for r in operation_availability(FfmpegSkill("/x", "0.11.0", ["probe", "cut", "join", "fit", "overlay", "reverse", "insert", "crop"]), full)}
        self.assertEqual({t: r["missing"] for t, r in rows.items() if r["status"] != "AVAILABLE"}, {"FREEZE": ["tool:ffmpeg-skill/freeze"]})
        rows = {r["type"]: r for r in operation_availability(FfmpegSkill("/x", "0.9.1", ["probe", "cut", "join", "fit", "overlay"]), full)}
        self.assertTrue(all(r["status"] == "MISSING" for r in rows.values()))
        rows = {r["type"]: r for r in operation_availability(None, None)}
        self.assertTrue(all(r["missing"] == ["ffmpeg-skill"] for r in rows.values()))
        # a doctor that lists nothing (older engine) only disqualifies on explicit `missing`
        rows = {r["type"]: r for r in operation_availability(skill, {"ffmpeg": "6", "ffprobe": "6", "ok": True, "missing": ["encoder:aac"], "available": None})}
        self.assertEqual(rows["CUT"]["missing"], ["encoder:aac"])
        self.assertEqual(rows["CUT"]["status"], "MISSING")


class FrameSemanticsAndEncodingTests(ExecutorHarness):
    """RESIZE / FIT / FILL targets are normalized before execution with ffmpeg-skill fit.py's own rule and verified exactly;
    the encoding profile is typed, closed, part of identity, and refused where it could not apply."""

    def test_an_odd_input_at_another_rate_is_conformed_to_an_even_frame(self):
        """fit.py of ffmpeg-skill 0.11 hands an odd frame to libx264 as it is ("width not divisible by 2"), so the conform names the
        even frame join.py makes of the input (floored). An even input's conform asks for no frame."""
        for size, want in (((321, 181), ["--aspect", "320:180", "--fit", "crop", "--width", "320"]),
                           ((640, 361), ["--aspect", "640:360", "--fit", "crop", "--width", "640"]), ((640, 360), [])):
            ex = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {"fps": 24}}],
                               probes={"A": self.probe(*size), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
            calls = []

            def call(tool, flags, inputs, calls=calls):
                calls.append((tool, flags))
                return "conformed.mp4"
            ex._whole_frame_inputs("c", call, [])
            self.assertEqual([t for t, _ in calls], ["fit", "fit"])
            self.assertEqual(calls[0][1][calls[0][1].index("trim") + 1:], want)

    def test_even_and_targets_follow_fit_py(self):
        self.assertEqual([operations.even(x) for x in (168.75, 140.625, 405, 721.78, 360, 361, 2275.5)], [170, 142, 406, 722, 360, 362, 2276])
        cases = [  # (op params, source frame) -> target, mirrors fit.py: out_w = width or (sw if ratio <= src_ratio else sh * ratio); out_h = even(out_w / ratio)
            ({"type": "RESIZE", "params": {"width": 300}}, (1280, 720), (300, 170)),
            ({"type": "RESIZE", "params": {"width": 250}}, (640, 360), (250, 142)),
            ({"type": "RESIZE", "params": {"width": 320}}, (640, 360), (320, 180)),
            ({"type": "FIT", "params": {"aspect": "9:16"}}, (1280, 720), (1280, 2276)),
            ({"type": "FILL", "params": {"aspect": "1:1"}}, (640, 360), (640, 640)),
            ({"type": "FIT", "params": {"aspect": "21:9"}}, (640, 360), (840, 360)),
            ({"type": "FIT", "params": {"aspect": "1:1", "width": 360}}, (640, 360), (360, 360)),
            ({"type": "FILL", "params": {"aspect": "4:3", "width": 334}}, (640, 360), (334, 250)),
        ]
        for op, (sw, sh), want in cases:
            ex = self.executor([dict(op, id="x", input="A")], probes={"A": self.probe(sw, sh), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
            self.assertEqual(ex.target_frame("x"), want, (op, sw, sh))
            self.assertEqual(ex.normalized("x")["target_frame"], list(want))
        # rotation metadata: the source is measured as displayed (640x360 stored, rotation 90 -> 360x640)
        rotated = self.probe(640, 360)
        rotated["video"]["rotation"] = 90
        ex = self.executor([{"id": "x", "type": "RESIZE", "input": "A", "params": {"width": 180}}], probes={"A": rotated, "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertEqual((ex.profile("A")["width"], ex.profile("A")["height"]), (360, 640))
        self.assertEqual(ex.target_frame("x"), (180, 320))
        # CONCAT (join.py): both given -> as given; one given -> the other from the first input's aspect, rounded; none -> the first input; floored to even
        odd = {"A": self.probe(641, 361), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}}
        ex = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}], probes=odd)
        self.assertEqual(ex.target_frame("c"), (640, 360))
        for params, first, want in (({"width": 300}, (640, 360), (300, 168)), ({"width": 300}, (360, 640), (300, 532)), ({"height": 250}, (640, 360), (444, 250)),
                                    ({"height": 250}, (360, 640), (140, 250)), ({"width": 1000}, (640, 360), (1000, 562)), ({"width": 300, "height": 250}, (360, 640), (300, 250))):
            ex = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": params}],
                               probes={"A": self.probe(*first), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
            self.assertEqual(ex.target_frame("c"), want, (params, first))
        # an odd input frame: normalized to even by RESIZE / FIT / FILL / CONCAT, refused up front by the frame-keeping operations
        for op in ({"type": "TRIM", "params": {"start": 0, "end": 1}}, {"type": "CUT", "params": {"keep": [{"start": 0, "end": 1}]}}, {"type": "SPEED", "params": {"factor": 2}},
                   {"type": "OVERLAY", "params": {"image": "logo"}}, {"type": "ROTATE", "params": {"degrees": 90}}):
            ex = self.executor([dict(op, id="x", input="A")], probes=dict(odd, logo={"duration": None, "video": {"width": 120, "height": 40}, "audio": None}))
            with self.assertRaises(EditError, msg=op["type"]) as cm:
                ex._check_media()
            self.assertEqual((cm.exception.code, cm.exception.details["reason"], cm.exception.details["frame"]), ("INVALID_INPUT", "odd_frame", [641, 361]))
        for op in ({"type": "RESIZE", "params": {"width": 202}}, {"type": "FIT", "params": {"aspect": "1:1"}}, {"type": "FILL", "params": {"aspect": "9:16"}}):
            ex = self.executor([dict(op, id="x", input="A")], probes=odd)
            ex._check_media()
            self.assertTrue(all(v % 2 == 0 for v in ex.target_frame("x")), op)
        # ROTATE swaps width x height for a 90 / 270 turn, keeps them for 180 or a flip alone
        for degrees, want in ((90, (360, 640)), (180, (640, 360)), (270, (360, 640))):
            ex = self.executor([{"id": "x", "type": "ROTATE", "input": "A", "params": {"degrees": degrees}}], probes={"A": self.probe(640, 360), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
            self.assertEqual(ex.target_frame("x"), want, degrees)
        ex = self.executor([{"id": "x", "type": "ROTATE", "input": "A", "params": {"flip": "h"}}], probes={"A": self.probe(640, 360), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertEqual(ex.target_frame("x"), (640, 360), "a flip alone never changes the frame size")
        # CROP delivers exactly its rectangle (ADR-016)
        ex = self.executor([{"id": "x", "type": "CROP", "input": "A", "params": {"x": 10, "y": 20, "width": 320, "height": 180}}], probes={"A": self.probe(640, 360), "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertEqual(ex.target_frame("x"), (320, 180))
        # non-square pixels: measured at the display size from ffmpeg-skill 3.1.6, at the stored size before (ADR-046)
        hdv = self.probe(1440, 1080)
        hdv["video"]["sample_aspect_ratio"] = "4:3"
        for version, want in (("3.1.6", {"CONCAT": (1920, 1080), "RESIZE": (640, 360), "FIT": (1920, 824), "OVERLAY": (1920, 1080), "TRIM": (1920, 1080), "ROTATE": (810, 1440)}),
                              ("3.1.5", {"CONCAT": (1440, 1080), "RESIZE": (640, 480), "FIT": (1440, 618), "OVERLAY": (1440, 1080), "TRIM": (1440, 1080), "ROTATE": (1080, 1440)})):
            for op in ({"type": "CONCAT", "inputs": ["A", "B"], "params": {}}, {"type": "RESIZE", "input": "A", "params": {"width": 640}}, {"type": "FIT", "input": "A", "params": {"aspect": "21:9"}},
                       {"type": "OVERLAY", "input": "A", "params": {"image": "logo"}}, {"type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}},
                       {"type": "ROTATE", "input": "A", "params": {"degrees": 90}}):
                ex = self.executor([dict(op, id="x")], probes={"A": hdv, "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
                ex.skill.version = version
                self.assertEqual(ex.target_frame("x"), want[op["type"]], (version, op["type"]))
        # the semantics block names the five types and no operation stretches
        sem = contract.skill_contract()["frame_semantics"]
        self.assertEqual(set(sem) - {"rules"}, {"RESIZE", "FIT", "FILL", "ROTATE", "CROP"})
        self.assertTrue(any("stretch" in r for r in sem["rules"]))

    def test_hdr_vfr_and_codec(self):
        hdr = self.probe()
        hdr["video"]["hdr"] = True
        vfr = self.probe()
        vfr["video"]["variable_frame_rate_suspected"] = True
        ex = self.executor([{"id": "c", "type": "CONCAT", "inputs": ["A", "B"], "params": {}}], probes={"A": hdr, "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        with self.assertRaises(EditError) as cm:
            ex._check_media()
        self.assertEqual((cm.exception.code, cm.exception.details["reason"]), ("INVALID_INPUT", "hdr_mismatch"))
        ex = self.executor([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}], probes={"A": hdr, "B": vfr, "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        ex._check_media()
        self.assertTrue(any("HDR" in w for w in ex.project.warnings) and any("variable-frame-rate" in w for w in ex.project.warnings), ex.project.warnings)
        self.assertEqual(ex.normalized("t")["video_codec"], "hevc")
        out = self.probe()
        out["video"]["codec"] = "h264"
        with self.assertRaises(EditError) as cm:
            ex._validate_media(ex.project.operations["t"], out, "x")
        self.assertEqual(cm.exception.details["reason"], "codec")
        out["video"]["codec"] = "hevc"
        ex._validate_media(ex.project.operations["t"], out, "x")
        # a keyframe TRIM may stream-copy: no codec claim
        ex = self.executor([{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1, "precision": "keyframe"}}], probes={"A": hdr, "B": self.probe(), "logo": {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}})
        self.assertIsNone(ex.normalized("t")["encoding"])
        ex._validate_media(ex.project.operations["t"], self.probe(), "x")

    def test_encoding_profile_is_typed_closed_and_part_of_identity(self):
        from video_editing_skill.compiler import compile_operation
        for good in ({"crf": 18}, {"preset": "veryfast"}, {"crf": 14, "preset": "veryslow"}, {"crf": 28}):
            self.assertEqual(operations.validate_encoding(good, "x"), good)
        for bad in ({}, {"crf": 13}, {"crf": 29}, {"crf": "18"}, {"crf": 18.5}, {"preset": "placebo"}, {"preset": "medium --tune film"}, {"codec": "libx264"},
                    {"bitrate": "5M"}, {"filter": "x"}, {"crf": True}, "fast", ["fast"]):
            with self.assertRaises(EditError, msg=str(bad)) as cm:
                operations.validate_encoding(bad, "x")
            self.assertEqual(cm.exception.code, "INVALID_REQUEST")
        base = [{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}]
        plain = parse_request(request(self.sources_(), base, [{"id": "o", "operation": "t", "path": "out/o.mp4"}]), self.policy)
        prof = parse_request(request(self.sources_(), base, [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20, "preset": "fast"}}]), self.policy)
        self.assertNotEqual(plain.operations["t"].operation_id, prof.operations["t"].operation_id, "a profile is part of the identity")
        again = parse_request(request(self.sources_(), base, [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"preset": "fast", "crf": 20}}]), self.policy)
        self.assertEqual(prof.operations["t"].operation_id, again.operations["t"].operation_id, "key order does not matter")
        self.assertEqual(prof.outputs["o"].encoding, {"crf": 20, "preset": "fast"})
        self.assertEqual(prof.operations["t"].to_dict()["encoding"], {"crf": 20, "preset": "fast"})
        step = compile_operation(prof.operations["t"])
        argv = step.argv_for(["/in/a.mp4"], "/ws/o.mp4")
        self.assertEqual(argv[argv.index("--crf") + 1], "20")
        self.assertEqual(argv[argv.index("--preset") + 1], "fast")
        self.assertNotIn("--crf", compile_operation(plain.operations["t"]).argv_for(["/in/a.mp4"], "/ws/o.mp4"), "no profile: the engine's defaults, no flags")
        # two outputs of one operation must agree; keyframe precision cannot take a profile
        with self.assertRaises(EditError) as cm:
            parse_request(request(self.sources_(), base, [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20}},
                                                          {"id": "p", "operation": "t", "path": "out/p.mp4", "encoding": {"crf": 22}}]), self.policy)
        self.assertEqual((cm.exception.code, cm.exception.details["reason"]), ("DEPENDENCY_ERROR", "conflicting_encodings"))
        parse_request(request(self.sources_(), base, [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20}},
                                                      {"id": "p", "operation": "t", "path": "out/p.mp4", "encoding": {"crf": 20}}]), self.policy)
        with self.assertRaises(EditError) as cm:
            parse_request(request(self.sources_(), [{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1, "precision": "keyframe"}}],
                                  [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20}}]), self.policy)
        self.assertEqual(cm.exception.details["reason"], "encoding_needs_reencode")
        with self.assertRaises(EditError) as cm:   # precision auto may stream-copy too (ADR-019)
            parse_request(request(self.sources_(), [{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1, "precision": "auto"}}],
                                  [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20}}]), self.policy)
        self.assertEqual(cm.exception.details["reason"], "encoding_needs_reencode")
        with self.assertRaises(EditError) as cm:   # precision smart copies the whole GOPs between its re-encoded edges (ADR-031)
            parse_request(request(self.sources_(), [{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1, "precision": "smart"}}],
                                  [{"id": "o", "operation": "t", "path": "out/o.mp4", "encoding": {"crf": 20}}]), self.policy)
        self.assertEqual(cm.exception.details["reason"], "encoding_needs_reencode")
        # the contract's encoding block is the source of truth for the vocabulary
        c = contract.skill_contract()
        self.assertEqual(c["encoding"], operations.ENCODING)
        self.assertIn("video codec choice", c["encoding"]["not_configurable"])
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "contract", "contract.json"), encoding="utf-8") as fh:
            self.assertEqual(c["request_shape"], json.load(fh)["request_shape"])

    def test_pinned_blocks_are_unchanged_since_0_8_0(self):
        """The blocks video-production-agent pins (PR #18 / #19) must be byte-identical to the golden copy.

        Bumped from 6.0 to 7.0 deliberately (docs/decisions.md ADR-036: OVERLAY refuses a video in params.image with
        INVALID_INPUT overlay_video_layer naming motion-graphics-skill video_overlay; its description and POSITION's
        reason say so). Before that, from 5.0 to 6.0 (docs/decisions.md ADR-031: TRIM / CUT `precision: smart`).
        Before that, from 4.0 to 5.0 (docs/decisions.md ADR-029: PUNCH_IN, CONDENSE, TRIM / CUT
        `precision: auto`, CONCAT `stinger` and the request / response shapes that came with them, shipped in
        0.4.8-0.4.18 under "4.0"). Before that, 0.3.0 to 0.4.0 (ADR-012: SPEED gained an optional `smooth`
        parameter). Each is a breaking contract_version change video-production-agent's SUPPORTED_SKILL_VERSIONS
        must widen before it accepts the release, same as 0.2.0 / 0.3.0 (ADR-009 / ADR-011); this test only
        guards against further *undocumented* drift from here, not against 0.8.0 itself.

        `engine` is deliberately excluded from the fields compared below: it is an additive block
        (docs/decisions.md ADR-008), free to drift as the ffmpeg-skill version range this Skill enforces changes
        (ADR-010 bumped it to >=0.10.0) — covered by test_drift_is_detected, not by this byte-identity freeze."""
        c = contract.skill_contract()
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tests", "contract", "contract.json"), encoding="utf-8") as fh:
            golden = json.load(fh)
        for k in ("schema", "skill_id", "version", "operations", "unsupported", "errors", "execution", "capabilities", "capability_names", "schemas",
                  "response_shape", "request_shape", "formats"):
            self.assertEqual(c[k], golden[k], k)
        # `version` moves with every release (the release workflow bumps it and regenerates the golden copy); the shape this
        # test guards is versioned by contract_version
        self.assertEqual(c["version"], golden["version"])
        self.assertEqual(c["contract_version"], "7.0")
        for t in c["tools"]:
            g = next(x for x in golden["tools"] if x["tool_id"] == t["tool_id"])
            for f in ("parameters", "required_capabilities", "inputs", "result_keys", "executed_by", "deterministic", "produces_output", "writes_media", "kind"):
                self.assertEqual(t[f], g[f], (t["tool_id"], f))


class CropTests(ExecutorHarness):
    """ECOSYSTEM_ROADMAP step 5, docs/decisions.md ADR-016: CROP -> ffmpeg-skill crop.py, exactly the rectangle the caller
    gives (never rounded), refused up front when it does not lie inside the input frame."""

    def test_params(self):
        p = operations.validate_params("CROP", {"x": 10, "y": 0, "width": 320, "height": 180}, "op")
        self.assertEqual(p, {"x": 10, "y": 0, "width": 320, "height": 180})
        for bad in ({"x": 0, "y": 0, "width": 320},                         # height missing
                    {"x": 0, "y": 0, "width": 321, "height": 180},          # odd: never rounded
                    {"x": -1, "y": 0, "width": 320, "height": 180},
                    {"x": True, "y": 0, "width": 320, "height": 180},
                    {"x": 0.5, "y": 0, "width": 320, "height": 180},
                    {"x": 0, "y": 0, "width": 0, "height": 180},
                    {"x": 0, "y": 0, "width": 320, "height": 180, "anchor": {"x": 0, "y": 0}}):
            with self.assertRaises(EditError, msg=bad) as cm:
                operations.validate_params("CROP", bad, "op")
            self.assertEqual(cm.exception.code, "INVALID_REQUEST")

    def test_compiles_to_crop_py(self):
        step = compile_operation(EditOperation("c", "CROP", ["A"], {"x": 10, "y": 20, "width": 320, "height": 180}, encoding={"crf": 20}))
        self.assertEqual((step.tool, step.argv_for(["/x/a.mp4"], "/x/o.mp4")),
                         ("ffmpeg-skill/crop", ["/x/a.mp4", "-o", "/x/o.mp4", "--x", "10", "--y", "20", "--width", "320", "--height", "180", "--crf", "20"]))

    def test_target_frame_and_timeline(self):
        logo = {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}
        ex = self.executor([{"id": "c", "type": "CROP", "input": "A", "params": {"x": 0, "y": 0, "width": 200, "height": 100}}],
                           probes={"A": self.probe(640, 360), "B": self.probe(), "logo": logo})
        self.assertEqual(ex.target_frame("c"), (200, 100))
        self.assertEqual(ex.normalized("c")["target_frame"], [200, 100])

    def test_a_rectangle_outside_the_frame_is_refused_before_execution(self):
        logo = {"duration": None, "video": {"width": 1, "height": 1}, "audio": None}
        for params in ({"x": 400, "y": 0, "width": 320, "height": 180}, {"x": 0, "y": 200, "width": 320, "height": 180}):
            ex = self.executor([{"id": "c", "type": "CROP", "input": "A", "params": params}], probes={"A": self.probe(640, 360), "B": self.probe(), "logo": logo})
            with self.assertRaises(EditError) as cm:
                ex._check_media()
            self.assertEqual((cm.exception.code, cm.exception.details["reason"]), ("INVALID_REQUEST", "crop_outside_frame"))
        # as displayed: a 640x360 source tagged rotation 90 is 360x640, so a tall rectangle fits and a wide one does not
        rotated = self.probe(640, 360)
        rotated["video"]["rotation"] = 90
        ex = self.executor([{"id": "c", "type": "CROP", "input": "A", "params": {"x": 0, "y": 0, "width": 360, "height": 600}}], probes={"A": rotated, "B": self.probe(), "logo": logo})
        ex._check_media()
        ex = self.executor([{"id": "c", "type": "CROP", "input": "A", "params": {"x": 0, "y": 0, "width": 600, "height": 360}}], probes={"A": rotated, "B": self.probe(), "logo": logo})
        with self.assertRaises(EditError):
            ex._check_media()
        # the input of a CROP may be another operation's output: its expected frame is what is checked
        ex = self.executor([{"id": "r", "type": "RESIZE", "input": "A", "params": {"width": 320}},
                            {"id": "c", "type": "CROP", "input": "r", "params": {"x": 0, "y": 0, "width": 320, "height": 200}}],
                           probes={"A": self.probe(640, 360), "B": self.probe(), "logo": logo})
        with self.assertRaises(EditError) as cm:
            ex._check_media()
        self.assertEqual(cm.exception.details["frame"], [320, 180])


class PunchWindowTests(unittest.TestCase):
    """PUNCH_IN's window (ADR-020): centred on the subject, inside the frame, holding the whole box, even sizes."""

    def test_window(self):
        from fractions import Fraction
        from video_editing_skill.operations import punch_window
        # a face left of centre: the window is pushed right only as far as the frame needs
        w = punch_window(320, 180, Fraction(2), {"x": 40, "y": 60, "width": 40, "height": 40})
        self.assertEqual(w, {"x": 0, "y": 34, "width": 160, "height": 90})
        # centred where there is room
        w = punch_window(1920, 1080, Fraction(3, 2), {"x": 900, "y": 400, "width": 120, "height": 160})
        self.assertEqual((w["width"], w["height"]), (1280, 720))
        self.assertEqual(w["x"], 320)
        self.assertEqual(w["y"], 120)
        for scale in (Fraction(11, 10), Fraction(2), Fraction(4)):
            for box in ({"x": 0, "y": 0, "width": 10, "height": 10}, {"x": 300, "y": 170, "width": 20, "height": 10}, {"x": 150, "y": 80, "width": 2, "height": 2}):
                win = punch_window(320, 180, scale, box)
                self.assertTrue(0 <= win["x"] and win["x"] + win["width"] <= 320 and 0 <= win["y"] and win["y"] + win["height"] <= 180, (scale, box, win))
                self.assertTrue(win["x"] <= box["x"] and box["x"] + box["width"] <= win["x"] + win["width"], (scale, box, win))
                self.assertTrue(win["y"] <= box["y"] and box["y"] + box["height"] <= win["y"] + win["height"], (scale, box, win))
                self.assertEqual((win["width"] % 2, win["height"] % 2), (0, 0))

    def test_refusals(self):
        from fractions import Fraction
        from video_editing_skill.operations import punch_window
        with self.assertRaises(EditError) as cm:
            punch_window(320, 180, Fraction(4), {"x": 0, "y": 0, "width": 100, "height": 20})
        self.assertEqual(cm.exception.details["reason"], "subject_larger_than_window")
        with self.assertRaises(EditError) as cm:
            punch_window(320, 180, Fraction(2), {"x": 300, "y": 0, "width": 40, "height": 20})
        self.assertEqual(cm.exception.details["reason"], "subject_outside_frame")
        with self.assertRaises(EditError):
            operations.validate_params("PUNCH_IN", {"start": 0, "end": 1, "scale": 1, "subject": {"x": 0, "y": 0, "width": 2, "height": 2}}, "op")
        with self.assertRaises(EditError):
            operations.validate_params("PUNCH_IN", {"start": 0, "end": 1, "scale": 2, "subject": {"x": 0, "y": 0, "width": 2}}, "op")


def _words(text, start=0.0, step=0.3):
    """A transcript with even word timings: 'word word ...' -> [{word, start, end}]."""
    out, t = [], start
    for w in text.split():
        out.append({"word": w, "start": round(t, 3), "end": round(t + step * 0.8, 3)})
        t += step
    return out


class RetakeProposalTests(unittest.TestCase):
    """ECOSYSTEM_ROADMAP step 14 (ADR-024): every retake in the fixture is proposed with its reason; clean speech gives no
    proposal at the default threshold; nothing is applied."""

    RETAKES = ("so um today we will look at the the budget and I went to the I went to the bank "
               "then th- this is where st store prices rise and we need uh we need more time thanks")

    def test_every_retake_is_proposed(self):
        from video_editing_skill.proposals import detect_retakes, load_words
        res = detect_retakes(load_words({"words": _words(self.RETAKES)}))
        got = [(p["kind"], p["text"]) for p in res["proposals"]]
        self.assertEqual(got, [("filler", "um"), ("repeat", "the"), ("repeat", "I went to the"), ("fragment", "th-"), ("fragment", "st"),
                               ("restart", "we need uh")], got)
        for p in res["proposals"]:
            self.assertEqual((p["label"], p["action"]), ("retake", "cut"))
            self.assertTrue(p["reason"] and 0.5 <= p["confidence"] <= 1)
            self.assertLess(Fraction(p["start"]["rational"]), Fraction(p["end"]["rational"]))
        # the repeat is cut up to where the kept saying starts
        rep = res["proposals"][2]
        words = _words(self.RETAKES)
        self.assertEqual(float(rep["end"]["seconds"]), words[[w["word"] for w in words].index("I", 13)]["start"])

    def test_clean_speech_has_no_proposal_at_the_default_threshold(self):
        from video_editing_skill.proposals import detect_retakes, load_words
        clean = ("good morning everyone it is a very very good day in the morning and in the evening we had had enough rain "
                 "so the team that that we hired will start on Monday thank you all")
        res = detect_retakes(load_words({"words": _words(clean)}))
        self.assertEqual(res["proposals"], [], res["proposals"])
        self.assertGreaterEqual(res["below_threshold"], 3, "the emphatic doubles are seen, and held below the threshold")
        low = detect_retakes(load_words({"words": _words(clean)}), min_confidence=0.2)
        self.assertEqual({p["rule"] for p in low["proposals"]}, {"repeat_emphatic"})

    def test_japanese_profile(self):
        from video_editing_skill.proposals import detect_retakes, load_words
        words = _words("えーと 今日 は 今日 は 予算 の 話 を し ます あのー 来月 から 来月 から 始め ます")
        res = detect_retakes(load_words({"words": words}), profile="ja")
        self.assertEqual([(p["kind"], p["text"]) for p in res["proposals"]],
                         [("filler", "えーと"), ("repeat", "今日 は"), ("filler", "あのー"), ("repeat", "来月 から")])
        self.assertEqual(detect_retakes(load_words({"words": words}))["proposals"][0]["kind"], "repeat", "the default profile is English: no ja fillers")

    def test_refusals_and_approval(self):
        from video_editing_skill.proposals import detect_retakes, load_words, to_segments
        with self.assertRaises(EditError):
            load_words({"words": [{"word": "a", "start": 1, "end": 0.5}]})
        with self.assertRaises(EditError):
            load_words({"words": [{"word": "a", "start": 1, "end": 1.2}, {"word": "b", "start": 0, "end": 0.2}]})
        with self.assertRaises(EditError):
            detect_retakes([], profile="xx")
        props = detect_retakes(load_words({"words": _words(self.RETAKES)}))["proposals"]
        segs = to_segments(props, ["p2", "p3"])
        self.assertEqual([s["label"] for s in segs], ["retake", "retake"])
        with self.assertRaises(EditError):
            to_segments(props, ["p99"])

    def test_cli_propose_writes_nothing(self):
        ws = make_workspace(self)
        path = os.path.join(ws, "in", "words.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"words": _words(self.RETAKES)}, fh)
        before = sorted(os.listdir(ws))
        from helpers import cli
        rc, out, err = cli(["propose", "-", "--json", "--workspace", ws],
                           stdin=json.dumps({"schema": "video-editing/propose@1", "retakes": {"transcript": "in/words.json"}}).encode())
        self.assertEqual(rc, 0, err)
        self.assertEqual((out["schema"], out["applied"], out["status"]), ("video-editing/proposals@1", False, "proposed"))
        self.assertEqual(len(out["proposals"]), 6)
        self.assertEqual(sorted(os.listdir(ws)), before)
        rc, out, err = cli(["propose", "-", "--json", "--workspace", ws], stdin=json.dumps({"schema": "video-editing/propose@1"}).encode())
        self.assertEqual(out["error"]["code"], "INVALID_REQUEST")


class ProposeProvidesTests(unittest.TestCase):
    """ECOSYSTEM_ROADMAP step 20 (ADR-044): `provides` names `propose` as the owner of the retake / duplicate candidates."""

    def test_propose_is_provided_once_and_resolves(self):
        c = contract.skill_contract()
        entries = [p for p in c["provides"] if p["tool_id"] == "video-editing/propose"]
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e["id"], e["writes_media"], e["applied"], e["kind"]), ("video.propose", False, False, "proposals"))
        self.assertEqual([p["id"] for p in c["provides"]].count("video.propose"), 1)
        ids = [p["id"] for p in c["provides"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len({p["tool_id"] for p in c["provides"]}), len(c["provides"]))
        # not an operation: no tool entry, no operation type, and the pinned blocks do not mention it
        self.assertNotIn("video.propose", {t["capability"] for t in c["tools"]})
        self.assertNotIn("video.propose", {x["capability"] for x in c["capabilities"]})

    def test_the_operation_entries_are_unchanged(self):
        c = contract.skill_contract()
        ops = [p for p in c["provides"] if p["id"] != "video.propose"]
        self.assertEqual(len(ops), len(contract.OPERATIONS))
        for p in ops:
            self.assertEqual(set(p), {"id", "lifecycle", "tool_id"})


class SpanCombineTests(unittest.TestCase):
    """ADR-025: and = where every measurement holds, or = wherever any holds, labelled with all that do."""

    def test_and_or(self):
        from video_editing_skill.proposals import combine_spans
        F = Fraction
        m = {"silence": [(F(5, 2), F(9, 2)), (F(10), F(11))], "static": [(F(2), F(5)), (F(10, 1), F(21, 2))]}
        a = combine_spans(m, "and", F(0))
        self.assertEqual([(x["start"]["rational"], x["end"]["rational"], x["label"]) for x in a],
                         [("5/2", "9/2", "silence+static"), ("10/1", "21/2", "silence+static")])
        o = combine_spans(m, "or", F(0))
        self.assertEqual([(x["start"]["rational"], x["end"]["rational"], x["label"]) for x in o],
                         [("2/1", "5/1", "silence+static"), ("10/1", "11/1", "silence+static")])
        self.assertEqual([x["label"] for x in combine_spans({"static": [(F(1), F(2))]}, "or", F(0))], ["static"])
        self.assertEqual(combine_spans(m, "and", F(1)), [x for x in a if x["start"]["rational"] == "5/2"])


class CondenseParamTests(unittest.TestCase):
    """CONDENSE (ADR-026): the pieces over the input, rules per label, refusals."""

    def test_pieces_and_timeline(self):
        p = operations.validate_params("CONDENSE", {"segments": [{"start": 4, "end": 5, "label": "retake"}, {"start": 1, "end": 2, "label": "silence"}],
                                                    "rules": {"silence": {"speed": 2}, "retake": "cut"}}, "op")
        pieces = operations.condense_pieces(p, Time.parse(6))
        self.assertEqual([(str(x["start"].value), str(x["end"].value), x["action"]) for x in pieces],
                         [("0", "1", "keep"), ("1", "2", "speed"), ("2", "4", "keep"), ("4", "5", "cut"), ("5", "6", "keep")])
        from video_editing_skill.timeline import _condense, Clip, Segment
        src = Clip(Time.parse(6), [Segment("A", Time.parse(0), Time.parse(6), Time.parse(0), Time.parse(6))])
        c = _condense(src, p)
        self.assertEqual(c.duration.value, Fraction(9, 2))
        self.assertEqual([(s.timeline_start.value, s.timeline_end.value, s.speed) for s in c.segments],
                         [(0, 1, 1), (1, Fraction(3, 2), 2), (Fraction(3, 2), Fraction(7, 2), 1), (Fraction(7, 2), Fraction(9, 2), 1)])

    def test_refusals(self):
        bad = [{"segments": [{"start": 0, "end": 2, "label": "a"}, {"start": 1, "end": 3, "label": "b"}], "rules": {"a": "cut", "b": "cut"}},
               {"segments": [{"start": 0, "end": 1, "label": "a"}], "rules": {"b": "cut"}},
               {"segments": [{"start": 0, "end": 1, "label": "a"}], "rules": {"a": {"speed": 1}}},
               {"segments": [{"start": 0, "end": 1, "label": "A B"}], "rules": {"A B": "cut"}},
               {"segments": [], "rules": {"a": "cut"}},
               {"segments": [{"start": 0, "end": 1, "label": "a"}], "rules": {"a": "drop"}}]
        for params in bad:
            with self.assertRaises(EditError, msg=params):
                operations.validate_params("CONDENSE", params, "op")


class CondenseReviewTests(unittest.TestCase):
    """CONDENSE output removed (ADR-027): only the cut spans, at speed 1, back to back."""

    def test_review_timeline(self):
        p = operations.validate_params("CONDENSE", {"segments": [{"start": 1, "end": 2, "label": "retake"}, {"start": 3, "end": 4, "label": "silence"},
                                                                 {"start": 5, "end": 5.5, "label": "retake"}],
                                                    "rules": {"retake": "cut", "silence": {"speed": 2}}, "output": "removed"}, "op")
        from video_editing_skill.timeline import _condense, Clip, Segment
        src = Clip(Time.parse(6), [Segment("A", Time.parse(0), Time.parse(6), Time.parse(0), Time.parse(6))])
        c = _condense(src, p)
        self.assertEqual(c.duration.value, Fraction(3, 2))
        self.assertEqual([(s.source_start.value, s.source_end.value, s.speed) for s in c.segments], [(1, 2, 1), (5, Fraction(11, 2), 1)])
        with self.assertRaises(EditError):
            operations.validate_params("CONDENSE", dict(p, output="both", segments=[{"start": 0, "end": 1, "label": "a"}], rules={"a": "cut"}), "op")


class SizeLimitParamTests(unittest.TestCase):
    """outputs[].max_size (ADR-028): units, refusals, the retry arithmetic."""

    def setUp(self):
        self.ws = make_workspace(self)
        write_fake_media(os.path.join(self.ws, "in", "a.mp4"))
        self.policy = PathPolicy(self.ws)

    def doc(self, out):
        return request([{"id": "A", "path": "in/a.mp4"}], [{"id": "t", "type": "TRIM", "input": "A", "params": {"start": 0, "end": 1}}], [out])

    def test_units_and_refusals(self):
        p = parse_request(self.doc({"id": "o", "operation": "t", "path": "out/o.mp4", "max_size": {"mb": 25}}), self.policy, hash_sources=False)
        self.assertEqual(p.outputs["o"].max_bytes, 25_000_000)
        p = parse_request(self.doc({"id": "o", "operation": "t", "path": "out/o.mp4", "max_size": {"mib": 8}}), self.policy, hash_sources=False)
        self.assertEqual(p.outputs["o"].max_bytes, 8 * 1024 * 1024)
        for out, reason in (({"max_size": {"mb": 25}, "encoding": {"crf": 20}}, "size_and_encoding"), ({"max_size": {"mb": 25}, "path": "out/o.mov"}, "size_needs_mp4")):
            with self.assertRaises(EditError) as cm:
                parse_request(self.doc(dict({"id": "o", "operation": "t", "path": "out/o.mp4"}, **out)), self.policy, hash_sources=False)
            self.assertEqual(cm.exception.details["reason"], reason)
        for bad in ({"mb": 0}, {"mb": 1, "kb": 1}, {"tb": 1}, {"kb": 10}, {"mb": True}):
            with self.assertRaises(EditError, msg=bad):
                parse_request(self.doc({"id": "o", "operation": "t", "path": "out/o.mp4", "max_size": bad}), self.policy, hash_sources=False)

    def test_retry_arithmetic(self):
        from video_editing_skill.executor import Executor
        self.assertIsNone(Executor.next_size_target(2.0, 1_950_000, 2_000_000))
        self.assertLess(Executor.next_size_target(2.0, 2_100_000, 2_000_000), 2.0 * 2_000_000 / 2_100_000)
        up = Executor.next_size_target(2.0, 1_600_000, 2_000_000)
        self.assertAlmostEqual(up, 2.0 * 0.95 * 2_000_000 / 1_600_000)

    def test_a_cancelled_export_is_not_a_size_failure(self):
        from unittest import mock
        from video_editing_skill import executor
        from video_editing_skill.ffmpeg_skill import FfmpegSkill
        project = parse_request(self.doc({"id": "o", "operation": "t", "path": "out/o.mp4", "max_size": {"mb": 25}}), self.policy, hash_sources=False)
        ex = executor.Executor(project, FfmpegSkill(self.ws, "4.0.0", ["probe", "cut", "join", "fit", "overlay", "export"]), {"ffmpeg": "6", "ffprobe": "6"})
        for flags, code in (({"interrupted": True}, "CANCELLED"), ({"timed_out": True}, "CANCELLED"), ({}, "OUTPUT_ERROR")):
            run = mock.Mock(ok=False, interrupted=False, timed_out=False, document=None, stderr_tail="boom", exit_code=1, tool="export")
            run.configure_mock(**flags)
            with mock.patch.object(executor, "run_tool", return_value=run), self.assertRaises(EditError) as cm:
                ex._deliver_sized("o", os.path.join(self.ws, "in", "a.mp4"), os.path.join(self.ws, "out", "p.mp4"), 25_000_000)
            self.assertEqual(cm.exception.code, code, flags)


class PngAlphaTests(unittest.TestCase):
    """alpha.alpha_coverage (ADR-032): every pixel's alpha from a PNG, whatever filter each scanline uses; no alpha -> None."""

    @staticmethod
    def png(width, height, depth, colour, rows, filters=(0,), extra=b"", interlace=0):
        import struct
        import zlib

        def chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        bpp = max(1, {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colour] * depth // 8)

        def paeth(a, b, c):
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            return a if pa <= pb and pa <= pc else (b if pb <= pc else c)
        out, prev = b"", bytes(len(rows[0]))
        for y, row in enumerate(rows):   # the encoder's side of each filter (PNG specification, section 9)
            f = filters[y % len(filters)]
            enc = bytearray()
            for i, x in enumerate(row):
                a = row[i - bpp] if i >= bpp else 0
                b, c = prev[i], (prev[i - bpp] if i >= bpp else 0)
                pred = {0: 0, 1: a, 2: b, 3: (a + b) >> 1, 4: paeth(a, b, c)}[f]
                enc.append((x - pred) & 0xFF)
            out += bytes([f]) + bytes(enc)
            prev = row
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, colour, 0, 0, interlace)) + extra
                + chunk(b"IDAT", zlib.compress(out)) + chunk(b"IEND", b""))

    def measure(self, data):
        import tempfile
        from video_editing_skill.alpha import alpha_coverage
        fd, path = tempfile.mkstemp(prefix="ves-alpha-", suffix=".png")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            return alpha_coverage(path)
        finally:
            os.remove(path)

    def test_rgba8_every_filter(self):
        w, h = 7, 5
        rows = [bytes(v for x in range(w) for v in ((x * 37 + y) % 256, (y * 11) % 256, x, 255 if (x, y) != (3, 2) else 120)) for y in range(h)]
        for filters in ((0,), (1,), (2,), (3,), (4,), (0, 1, 2, 3, 4)):
            m = self.measure(self.png(w, h, 8, 6, rows, filters))
            self.assertEqual((m["pixels"], m["below"], m["min_alpha"]), (35, 1, 120.0), filters)

    def test_rgba16_opaque_within_two_of_255(self):
        # 65520 is how ffmpeg writes a 10-bit ProRes alpha of 1023 (254.94 of 255): opaque; 64764 (252.0) is not
        def row(alphas):
            return b"".join(bytes([0, 1, 0, 2, 0, 3]) + a.to_bytes(2, "big") for a in alphas)
        rows = [row([65535, 65520, 65280]), row([65021, 65535, 65535])]
        m = self.measure(self.png(3, 2, 16, 6, rows, (0, 4)))
        self.assertEqual((m["below"], m["min_alpha"], m["threshold"]), (0, 253.0, 253))
        m = self.measure(self.png(3, 2, 16, 6, [row([65535, 65535, 65535]), row([64764, 65535, 0])], (2,)))
        self.assertEqual((m["below"], m["min_alpha"]), (2, 0.0))

    def test_grey_alpha_and_palette(self):
        m = self.measure(self.png(4, 1, 8, 4, [bytes([9, 255, 9, 255, 9, 0, 9, 253])]))
        self.assertEqual((m["below"], m["min_alpha"]), (1, 0.0))
        # a 2-bit palette: entry 1 is transparent (tRNS), entries without a tRNS value are opaque
        import struct
        import zlib
        plte = struct.pack(">I", 12) + b"PLTE" + bytes(12) + struct.pack(">I", zlib.crc32(b"PLTE" + bytes(12)) & 0xFFFFFFFF)
        trns = struct.pack(">I", 2) + b"tRNS" + bytes([255, 0]) + struct.pack(">I", zlib.crc32(b"tRNS" + bytes([255, 0])) & 0xFFFFFFFF)
        m = self.measure(self.png(5, 1, 2, 3, [bytes([0b00011011, 0b00000000])], extra=plte + trns))   # indices 0, 1, 2, 3, 0
        self.assertEqual((m["pixels"], m["below"]), (5, 1))
        m = self.measure(self.png(5, 1, 2, 3, [bytes([0b00011011, 0b00000000])], extra=plte))
        self.assertEqual(m["below"], 0, "no tRNS: every palette entry is opaque")

    def test_no_alpha_to_read_is_none(self):
        self.assertIsNone(self.measure(self.png(2, 1, 8, 2, [bytes(6)])), "RGB: the alpha was dropped")
        self.assertIsNone(self.measure(self.png(2, 1, 8, 6, [bytes(8)], interlace=1)))
        self.assertIsNone(self.measure(b"not a png"))
        self.assertIsNone(self.measure(self.png(2, 2, 8, 6, [bytes(8), bytes(8)])[:-30]), "truncated")
