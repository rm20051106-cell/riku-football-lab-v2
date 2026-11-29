import ast
import math
import pathlib
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
BACKEND_SOURCE = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
BACKEND_TREE = ast.parse(BACKEND_SOURCE)
HTML_SOURCE = (ROOT / "index.html").read_text(encoding="utf-8")


def function_node(name):
    return next(
        node for node in BACKEND_TREE.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def load_sampling_helpers():
    nodes = [function_node("build_form_sampling_plan"),
             function_node("advance_form_sampling_cursor")]
    namespace = {
        "np": SimpleNamespace(isfinite=math.isfinite),
        "FORM_SAMPLE_RATE": 4.0,
        "FORM_MAX_SAMPLES": 240,
    }
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(module, "<stage70-form-sampling>", "exec"), namespace)
    return namespace


class Stage70FormSamplingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        helpers = load_sampling_helpers()
        cls.plan = staticmethod(helpers["build_form_sampling_plan"])
        cls.advance = staticmethod(helpers["advance_form_sampling_cursor"])

    def sampled_indices(self, fps, total_frames):
        plan = self.plan(fps)
        cursor = 0.0
        indices = []
        for frame_index in range(total_frames):
            due, cursor = self.advance(frame_index, cursor, plan["frame_interval"])
            if due and len(indices) < plan["sample_limit"]:
                indices.append(frame_index)
        return plan, indices

    def test_30fps_sixty_second_video_keeps_four_fps_across_full_duration(self):
        plan, indices = self.sampled_indices(30.0, 1800)
        self.assertEqual(plan["sampling_rate_fps"], 4.0)
        self.assertEqual(plan["sampling_interval_seconds"], 0.25)
        self.assertEqual(plan["sample_limit"], 240)
        self.assertEqual(len(indices), 240)
        self.assertEqual(indices[0], 0)
        self.assertGreater(indices[-1] / 30.0, 59.5)
        gaps = [right - left for left, right in zip(indices, indices[1:])]
        self.assertEqual(set(gaps), {7, 8})

    def test_60fps_and_24fps_use_fractional_cadence_without_duplicate_frames(self):
        for fps, expected_gap in ((60.0, 15), (24.0, 6)):
            with self.subTest(fps=fps):
                plan, indices = self.sampled_indices(fps, int(fps * 60))
                self.assertEqual(plan["sampling_rate_fps"], 4.0)
                self.assertEqual(len(indices), 240)
                self.assertEqual(set(right - left for left, right in zip(indices, indices[1:])),
                                 {expected_gap})

    def test_source_below_target_rate_is_never_oversampled(self):
        plan, indices = self.sampled_indices(2.0, 120)
        self.assertEqual(plan["sampling_rate_fps"], 2.0)
        self.assertEqual(plan["sampling_interval_seconds"], 0.5)
        self.assertEqual(indices, list(range(120)))

    def test_invalid_source_rate_uses_conservative_one_frame_per_second_fallback(self):
        for fps in (0, -1, float("nan"), float("inf"), None, "invalid"):
            with self.subTest(fps=fps):
                plan = self.plan(fps)
                self.assertEqual(plan["sampling_rate_fps"], 1.0)
                self.assertEqual(plan["sampling_interval_seconds"], 1.0)
                self.assertEqual(plan["frame_interval"], 1.0)

    def test_form_pipeline_uses_form_plan_but_match_pipeline_keeps_match_constants(self):
        node = function_node("process_video")
        source = ast.get_source_segment(BACKEND_SOURCE, node)
        self.assertIn('form_sampling_plan = build_form_sampling_plan(fps)', source)
        self.assertIn('max_samples = form_sampling_plan["sample_limit"]', source)
        self.assertIn('target_sample_rate = MATCH_SAMPLE_RATE', source)
        self.assertIn('max_samples = MATCH_MAX_SAMPLES', source)
        self.assertIn('advance_form_sampling_cursor(', source)

    def test_saved_detailed_timeline_expands_without_changing_compact_timeline(self):
        self.assertIn("const timeline=rawFrames.filter((_,i)=>i%stride===0).slice(0,8)", HTML_SOURCE)
        self.assertIn("const phaseTimeline=rawFrames.slice(0,240)", HTML_SOURCE)
        self.assertNotIn("const phaseTimeline=rawFrames.slice(0,120)", HTML_SOURCE)

    def test_legacy_sampling_and_existing_phase_candidate_contracts_remain_compatible(self):
        self.assertIn('"sampling_interval_seconds": round(actual_interval, 3)', BACKEND_SOURCE)
        self.assertIn('"sampling_rate_fps": round(1 / actual_interval, 2)', BACKEND_SOURCE)
        self.assertIn('summary["kick_phase_candidates"] = kick_phase_candidates', BACKEND_SOURCE)
        self.assertIn('"impact", "label": "インパクト", "status": "manual_review_required"', BACKEND_SOURCE)
        self.assertIn("FORM_MAX_SAMPLES = 240", BACKEND_SOURCE)


    @classmethod
    def load_kick_phase_builder(cls):
        node = function_node("build_kick_phase_candidates")
        namespace = {"np": SimpleNamespace(isfinite=math.isfinite)}
        exec(compile(ast.Module(body=[node], type_ignores=[]),
                     "<stage70-kick-phase>", "exec"), namespace)
        return namespace["build_kick_phase_candidates"]

    def kick_frames(self, speeds):
        return [
            {"time_seconds": index * 0.25,
             "right_foot_image_motion_per_sec": speed,
             "left_foot_image_motion_per_sec": 0.1}
            for index, speed in enumerate(speeds)
        ]

    def test_4fps_isolated_short_peak_is_not_promoted_to_kick_or_impact(self):
        build = self.load_kick_phase_builder()
        result = build(self.kick_frames([0.05, 0.06, 1.0, 0.04, 0.05]),
                       0.25, "right")
        phases = {phase["key"]: phase for phase in result["phases"]}

        self.assertIsNone(result["preferred_foot_peak_candidate"])
        self.assertEqual(result["feet"]["right"]["status"], "insufficient_peak_support")
        self.assertEqual(phases["swing"]["status"], "manual_review_required")
        self.assertEqual(phases["impact"]["status"], "manual_review_required")
        self.assertIsNone(phases["impact"]["time_seconds"])

    def test_4fps_supported_swing_peak_still_never_confirms_ball_contact_time(self):
        build = self.load_kick_phase_builder()
        result = build(self.kick_frames([0.1, 0.4, 1.0, 0.2, 0.1]),
                       0.25, "right")
        phases = {phase["key"]: phase for phase in result["phases"]}

        self.assertIsNotNone(result["preferred_foot_peak_candidate"])
        self.assertEqual(phases["swing"]["status"], "candidate_only")
        self.assertEqual(phases["impact"]["status"], "manual_review_required")
        self.assertIsNone(phases["impact"]["time_seconds"])
        self.assertNotIn("impact_time_seconds", result)


    def test_4fps_candidate_time_is_observed_sample_time_not_interpolated_event_time(self):
        build = self.load_kick_phase_builder()
        frames = self.kick_frames([0.1, 0.4, 1.0, 0.2, 0.1])
        result = build(frames, 0.25, "right")
        candidate = result["preferred_foot_peak_candidate"]
        phases = {phase["key"]: phase for phase in result["phases"]}

        # The timestamp identifies the sampled frame carrying the peak, not
        # an inferred continuous-time peak or a ball-contact instant.
        self.assertEqual(candidate["frame_index"], 2)
        self.assertEqual(candidate["time_seconds"], frames[2]["time_seconds"])
        self.assertEqual(candidate["time_seconds"], 0.5)
        self.assertEqual(phases["swing"]["status"], "candidate_only")
        self.assertEqual(phases["swing"]["time_source"], "preferred_foot_peak")
        self.assertEqual(phases["impact"]["status"], "manual_review_required")
        self.assertIsNone(phases["impact"]["time_seconds"])


def load_process_video_harness(fps, total_frames, frame_limit=240, capture_opened=True, analyze_frame_fn=None):
    """Load process_video with deterministic, in-memory video and analysis dependencies."""
    node = function_node("process_video")
    class TestHTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(str(detail))
            self.status_code = status_code
            self.detail = detail

    class FakeFrame:
        shape = (480, 640, 3)

        def __init__(self, index):
            self.index = index

    class FakeCapture:
        def __init__(self):
            self.read_calls = 0
            self.released = False
            self.index = 0

        def isOpened(self):
            return capture_opened

        def get(self, prop):
            if prop == 1:
                return fps
            if prop == 2:
                return total_frames
            return 0

        def read(self):
            self.read_calls += 1
            if self.index >= total_frames:
                return False, None
            frame = FakeFrame(self.index)
            self.index += 1
            return True, frame

        def release(self):
            self.released = True

    capture = FakeCapture()

    class FakePose:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    cv2_stub = SimpleNamespace(
        VideoCapture=lambda path: capture,
        CAP_PROP_FPS=1,
        CAP_PROP_FRAME_COUNT=2,
        CAP_PROP_POS_FRAMES=3,
        INTER_AREA=4,
    )
    np_stub = SimpleNamespace(mean=lambda values: sum(values) / len(values))
    sampling_helpers = load_sampling_helpers()
    namespace = {
        "cv2": cv2_stub,
        "HTTPException": TestHTTPException,
        "MAX_MATCH_SECONDS": 1200,
        "MAX_SECONDS": 60,
        "MATCH_SAMPLE_RATE": 2.0,
        "MATCH_MAX_SAMPLES": 2400,
        "FORM_SAMPLE_RATE": 4.0,
        "FORM_MAX_SAMPLES": frame_limit,
        "build_form_sampling_plan": sampling_helpers["build_form_sampling_plan"],
        "advance_form_sampling_cursor": sampling_helpers["advance_form_sampling_cursor"],
        "mp_pose": SimpleNamespace(Pose=FakePose),
        "analyze_frame": analyze_frame_fn or (lambda frame, pose: {
            "source_frame_index": frame.index,
            "landmarks": {},
        }),
        "has_adjacent_sample_timing": lambda *args: False,
        "image_motion_per_width_per_second": lambda *args: None,
        "build_kick_phase_candidates": lambda *args, **kwargs: {"phases": []},
        "build_video_scan_quality": lambda sampled, detected: {
            "sampled_video_frames": sampled, "pose_detected_frames": detected,
        },
        "build_form_capture_quality": lambda frames: {"status": "test"},
        "camera_angle_guidance": lambda angle: {},
        "np": np_stub,
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]),
                 "<stage70-process-video>", "exec"), namespace)
    return namespace["process_video"], capture, namespace["TestHTTPException"]


class Stage70ProcessVideoFpsValidationTests(unittest.TestCase):
    def test_invalid_fps_stops_before_read_with_explicit_error_and_releases_capture(self):
        expected_detail = "動画のFPSを取得できません。別形式の動画をお試しください。"
        for fps in (0, None, float("nan"), float("inf"), -1):
            with self.subTest(fps=fps):
                process_video, capture, error_type = load_process_video_harness(
                    fps, total_frames=1800
                )
                with self.assertRaises(error_type) as raised:
                    process_video("fake.mp4", "form")
                self.assertEqual(raised.exception.status_code, 422)
                self.assertEqual(raised.exception.detail, expected_detail)
                self.assertEqual(capture.read_calls, 0)
                self.assertTrue(capture.released)

    def test_30fps_process_video_reads_real_loop_at_four_fps_for_240_samples(self):
        process_video, capture, _ = load_process_video_harness(
            30.0, total_frames=1800
        )
        result = process_video("fake.mp4", "form")
        summary = result["summary"]
        frames = summary["frames"]
        indices = [frame["source_frame_index"] for frame in frames]

        self.assertEqual(len(frames), 240)
        self.assertEqual(summary["sampling_interval_seconds"], 0.25)
        self.assertEqual(summary["sampling_rate_fps"], 4.0)
        self.assertEqual(indices[0], 0)
        self.assertEqual(set(right - left for left, right in zip(indices, indices[1:])), {7, 8})
        self.assertEqual(
            [frame["time_seconds"] for frame in frames],
            [round(index / 30.0, 2) for index in indices],
        )
        self.assertEqual(capture.read_calls, 1794)
        self.assertTrue(capture.released)

    def test_valid_fps_duration_over_limit_is_rejected_before_read(self):
        process_video, capture, error_type = load_process_video_harness(
            30.0, total_frames=1801
        )
        with self.assertRaises(error_type) as raised:
            process_video("fake.mp4", "form")
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(capture.read_calls, 0)
        self.assertTrue(capture.released)


    def test_invalid_fps_with_large_frame_count_stops_before_read(self):
        expected_detail = "動画のFPSを取得できません。別形式の動画をお試しください。"
        for fps in (0, None, float("nan"), float("inf"), -1):
            with self.subTest(fps=fps):
                process_video, capture, error_type = load_process_video_harness(
                    fps, total_frames=100000
                )
                with self.assertRaises(error_type) as raised:
                    process_video("fake.mp4", "form")
                self.assertEqual(raised.exception.status_code, 422)
                self.assertEqual(raised.exception.detail, expected_detail)
                self.assertEqual(capture.read_calls, 0)
                self.assertTrue(capture.released)

    def test_capture_open_failure_releases_without_reading(self):
        process_video, capture, error_type = load_process_video_harness(
            30.0, total_frames=1800, capture_opened=False
        )
        with self.assertRaises(error_type) as raised:
            process_video("fake.mp4", "form")
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(capture.read_calls, 0)
        self.assertTrue(capture.released)

    def test_analysis_exception_propagates_and_releases_capture(self):
        class AnalysisFailure(RuntimeError):
            pass

        def fail_analysis(frame, pose):
            raise AnalysisFailure("synthetic analysis failure")

        process_video, capture, _ = load_process_video_harness(
            30.0, total_frames=1800, analyze_frame_fn=fail_analysis
        )
        with self.assertRaisesRegex(AnalysisFailure, "synthetic analysis failure"):
            process_video("fake.mp4", "form")
        self.assertEqual(capture.read_calls, 1)
        self.assertTrue(capture.released)


if __name__ == "__main__":
    unittest.main()
