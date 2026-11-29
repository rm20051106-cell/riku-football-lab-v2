import ast
import pathlib
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def load_function(name, namespace):
    node = next(
        item for item in TREE.body
        if isinstance(item, ast.FunctionDef) and item.name == name
    )
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<capture-lifecycle>", "exec"), namespace)
    return namespace[name]


class FakeHTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class FakeCapture:
    def __init__(self, opened=True, fps=0, total=0, get_error=None, read_error=None):
        self.opened = opened
        self.fps = fps
        self.total = total
        self.get_error = get_error
        self.read_error = read_error
        self.release_calls = 0

    def isOpened(self):
        return self.opened

    def get(self, prop):
        if self.get_error == prop:
            raise RuntimeError("metadata read failed")
        return self.fps if prop == 1 else self.total

    def set(self, *args):
        return True

    def read(self):
        if self.read_error:
            raise RuntimeError("frame read failed")
        return False, None

    def grab(self):
        return False

    def release(self):
        self.release_calls += 1


class FakeLandmarkerContext:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeFrame:
    shape = (480, 640, 3)


class ReadableFakeCapture(FakeCapture):
    def read(self):
        if self.read_error:
            raise RuntimeError("frame read failed")
        return True, FakeFrame()


class FailingGrabCapture(FakeCapture):
    def grab(self):
        raise RuntimeError("grab failed")


class FailingSetCapture(FakeCapture):
    def set(self, *args):
        raise RuntimeError("seek failed")


class FakeProcessingLandmarker(FakeLandmarkerContext):
    def __init__(self, detect_error=None):
        self.detect_error = detect_error

    def detect_for_video(self, image, timestamp_ms):
        if self.detect_error:
            raise self.detect_error
        return SimpleNamespace(pose_landmarks=[])


def configure_match_frame_namespace(
    namespace,
    iterator,
    detect_error=None,
    cvt_error=None,
    sample_limit=10,
):
    namespace["build_match_sampling_plan"] = lambda fps, total: {
        "frame_interval": 1,
        "sampling_interval_seconds": 1,
        "sample_limit": sample_limit,
    }
    namespace["iter_sampled_video_frames"] = iterator

    def convert_frame(frame, code):
        if cvt_error:
            raise cvt_error
        return object()

    namespace["cv2"].COLOR_BGR2RGB = 4
    namespace["cv2"].cvtColor = convert_frame
    namespace["mp"] = SimpleNamespace(
        Image=lambda **kwargs: object(),
        ImageFormat=SimpleNamespace(SRGB="SRGB"),
    )
    namespace["mp_vision"].PoseLandmarker.create_from_options = (
        lambda options: FakeProcessingLandmarker(detect_error)
    )


def common_namespace(capture, options_error=False, iterator_error=False):
    def make_options(**kwargs):
        if options_error:
            raise RuntimeError("options construction failed")
        return object()

    def iter_frames(*args):
        if iterator_error:
            raise RuntimeError("sample iterator failed")
        return iter(())

    return {
        "cv2": SimpleNamespace(
            VideoCapture=lambda path: capture,
            CAP_PROP_FPS=1,
            CAP_PROP_FRAME_COUNT=2,
            CAP_PROP_POS_FRAMES=3,
        ),
        "HTTPException": FakeHTTPException,
        "RuntimeError": RuntimeError,
        "MAX_MATCH_SECONDS": 1200,
        "POSE_LANDMARKER_MODEL": "fake.task",
        "os": SimpleNamespace(path=SimpleNamespace(exists=lambda path: True)),
        "build_match_sampling_plan": lambda fps, total: {
            "frame_interval": 1, "sampling_interval_seconds": 1,
            "sample_limit": 10,
        },
        "mp_python": SimpleNamespace(BaseOptions=lambda **kwargs: object()),
        "mp_vision": SimpleNamespace(
            PoseLandmarkerOptions=make_options,
            RunningMode=SimpleNamespace(VIDEO="VIDEO"),
            PoseLandmarker=SimpleNamespace(create_from_options=lambda options: FakeLandmarkerContext()),
        ),
        "iter_sampled_video_frames": iter_frames,
        "time": __import__("time"),
        "associate_person_tracks": lambda *args, **kwargs: {
            "provisional_track_count": 0, "tracks": [],
        },
    }


class MatchCaptureLifecycleTests(unittest.TestCase):
    def run_match(self, capture, **kwargs):
        namespace = common_namespace(capture, **kwargs)
        fn = load_function("process_match_video", namespace)
        return fn("fake.mp4")

    def test_match_open_failure_releases_capture(self):
        capture = FakeCapture(opened=False)
        with self.assertRaises(FakeHTTPException) as raised:
            self.run_match(capture)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(capture.release_calls, 1)

    def test_match_fps_and_frame_count_read_failures_release_capture(self):
        for prop in (1, 2):
            with self.subTest(prop=prop):
                capture = FakeCapture(get_error=prop)
                with self.assertRaises(RuntimeError):
                    self.run_match(capture)
                self.assertEqual(capture.release_calls, 1)

    def test_match_pose_options_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        with self.assertRaises(RuntimeError):
            self.run_match(capture, options_error=True)
        self.assertEqual(capture.release_calls, 1)

    def test_match_sampling_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        with self.assertRaises(RuntimeError):
            self.run_match(capture, iterator_error=True)
        self.assertEqual(capture.release_calls, 1)

    def test_match_no_detected_frames_keeps_existing_422_and_releases(self):
        capture = FakeCapture(fps=30, total=300)
        with self.assertRaises(FakeHTTPException) as raised:
            self.run_match(capture)
        self.assertEqual(raised.exception.status_code, 422)
        self.assertEqual(capture.release_calls, 1)


    def run_match_with_frames(
        self,
        capture,
        iterator,
        detect_error=None,
        cvt_error=None,
        sample_limit=10,
    ):
        namespace = common_namespace(capture)
        configure_match_frame_namespace(
            namespace,
            iterator,
            detect_error=detect_error,
            cvt_error=cvt_error,
            sample_limit=sample_limit,
        )
        fn = load_function("process_match_video", namespace)
        return fn("fake.mp4")

    def test_match_iterator_failure_after_first_frame_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)

        def frames(*args):
            yield 0, FakeFrame()
            raise RuntimeError("iterator failed after first frame")

        with self.assertRaisesRegex(RuntimeError, "after first frame"):
            self.run_match_with_frames(capture, frames)
        self.assertEqual(capture.release_calls, 1)

    def test_match_grab_failure_releases_capture(self):
        capture = FailingGrabCapture(fps=30, total=300)

        def frames(*args):
            yield 0, FakeFrame()

        with self.assertRaisesRegex(RuntimeError, "grab failed"):
            self.run_match_with_frames(
                capture,
                frames,
                sample_limit=1,
            )
        self.assertEqual(capture.release_calls, 1)

    def test_match_extra_frame_after_sample_limit_returns_413_and_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        capture.grab = lambda: True

        def frames(*args):
            yield 0, FakeFrame()

        with self.assertRaises(FakeHTTPException) as raised:
            self.run_match_with_frames(
                capture,
                frames,
                sample_limit=1,
            )

        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(capture.release_calls, 1)

    def test_match_cvtcolor_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)

        def frames(*args):
            yield 0, FakeFrame()

        with self.assertRaisesRegex(RuntimeError, "cvtColor failed"):
            self.run_match_with_frames(
                capture,
                frames,
                cvt_error=RuntimeError("cvtColor failed"),
            )
        self.assertEqual(capture.release_calls, 1)

    def test_match_pose_inference_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)

        def frames(*args):
            yield 0, FakeFrame()

        with self.assertRaisesRegex(RuntimeError, "inference failed"):
            self.run_match_with_frames(
                capture,
                frames,
                detect_error=RuntimeError("inference failed"),
            )
        self.assertEqual(capture.release_calls, 1)

    def test_match_duration_limit_releases_capture(self):
        capture = FakeCapture(fps=1, total=1201)
        with self.assertRaises(FakeHTTPException) as raised:
            self.run_match(capture)
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(capture.release_calls, 1)


    def test_match_pose_model_missing_returns_503_and_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        namespace = common_namespace(capture)
        namespace["os"].path.exists = lambda path: False
        fn = load_function("process_match_video", namespace)

        with self.assertRaises(FakeHTTPException) as raised:
            fn("fake.mp4")
        self.assertEqual(raised.exception.status_code, 503)
        self.assertIn("モデルが見つかりません", raised.exception.detail)
        self.assertEqual(capture.release_calls, 1)

    def test_match_progress_callback_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        namespace = common_namespace(capture)

        def frames(*args):
            yield 0, FakeFrame()

        configure_match_frame_namespace(namespace, frames)
        fn = load_function("process_match_video", namespace)

        def fail_progress(progress):
            raise RuntimeError("progress callback failed")

        with self.assertRaisesRegex(RuntimeError, "progress callback failed"):
            fn("fake.mp4", progress_callback=fail_progress)
        self.assertEqual(capture.release_calls, 1)


class DenseCandidateCaptureLifecycleTests(unittest.TestCase):
    def run_candidate(self, capture, options_error=False):
        namespace = common_namespace(capture, options_error=options_error)
        fn = load_function("analyze_candidate_clip_dense", namespace)
        return fn("fake.mp4", max_samples=1)

    def test_candidate_set_failure_releases_capture(self):
        capture = FailingSetCapture(fps=30, total=300)
        with self.assertRaisesRegex(RuntimeError, "seek failed"):
            self.run_candidate(capture)
        self.assertEqual(capture.release_calls, 1)

    def test_candidate_cvtcolor_failure_releases_capture(self):
        capture = ReadableFakeCapture(fps=30, total=300)
        namespace = common_namespace(capture)
        namespace["cv2"].COLOR_BGR2RGB = 4

        def fail_convert(frame, code):
            raise RuntimeError("cvtColor failed")

        namespace["cv2"].cvtColor = fail_convert
        fn = load_function("analyze_candidate_clip_dense", namespace)

        with self.assertRaisesRegex(RuntimeError, "cvtColor failed"):
            fn("fake.mp4", max_samples=1)
        self.assertEqual(capture.release_calls, 1)

    def test_candidate_pose_inference_failure_releases_capture(self):
        capture = ReadableFakeCapture(fps=30, total=300)
        namespace = common_namespace(capture)

        configure_match_frame_namespace(
            namespace,
            iter(()),
            detect_error=RuntimeError("candidate inference failed"),
        )

        fn = load_function("analyze_candidate_clip_dense", namespace)

        with self.assertRaisesRegex(
            RuntimeError,
            "candidate inference failed",
        ):
            fn("fake.mp4", max_samples=1)

        self.assertEqual(capture.release_calls, 1)

    def test_candidate_open_failure_releases_capture(self):
        capture = FakeCapture(opened=False)
        with self.assertRaisesRegex(RuntimeError, "候補動画を開けませんでした"):
            self.run_candidate(capture)
        self.assertEqual(capture.release_calls, 1)

    def test_candidate_fps_and_frame_count_read_failures_release_capture(self):
        for prop in (1, 2):
            with self.subTest(prop=prop):
                capture = FakeCapture(get_error=prop)
                with self.assertRaises(RuntimeError):
                    self.run_candidate(capture)
                self.assertEqual(capture.release_calls, 1)

    def test_candidate_pose_options_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        with self.assertRaises(RuntimeError):
            self.run_candidate(capture, options_error=True)
        self.assertEqual(capture.release_calls, 1)

    def test_candidate_landmarker_creation_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300)
        namespace = common_namespace(capture)

        def fail_create(options):
            raise RuntimeError("candidate landmarker creation failed")

        namespace["mp_vision"].PoseLandmarker.create_from_options = fail_create

        fn = load_function("analyze_candidate_clip_dense", namespace)

        with self.assertRaisesRegex(
            RuntimeError,
            "candidate landmarker creation failed",
        ):
            fn("fake.mp4", max_samples=1)

        self.assertEqual(capture.release_calls, 1)

    def test_candidate_frame_read_failure_releases_capture(self):
        capture = FakeCapture(fps=30, total=300, read_error=True)
        with self.assertRaises(RuntimeError):
            self.run_candidate(capture)
        self.assertEqual(capture.release_calls, 1)

    def test_candidate_normal_empty_scan_preserves_result_and_releases(self):
        capture = FakeCapture(fps=0, total=0)
        result = self.run_candidate(capture)
        self.assertEqual(result["sampled_frames"], 0)
        self.assertEqual(result["sampling_rate_fps"], 1.5)
        self.assertEqual(capture.release_calls, 1)


if __name__ == "__main__":
    unittest.main()
