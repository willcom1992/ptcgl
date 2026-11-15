"""画面キャプチャの変換と OCR の事前読み込みのテスト（実際の画面・モデルは使わない）。"""

from __future__ import annotations

import numpy as np
import pytest

from ptcgl.capture.screen import ScreenCapture
from ptcgl.config import AppConfig
from ptcgl.recognition.ocr import OcrEngine, cpu_mem_arena_enabled


class _FakeSct:
    def __init__(self, shot: np.ndarray) -> None:
        self.shot = shot
        self.monitors = [{}, {"left": 0, "top": 0, "width": 4, "height": 3}]
        self.closed = False

    def grab(self, monitor: dict) -> np.ndarray:
        return self.shot

    def close(self) -> None:
        self.closed = True


def test_grab_returns_contiguous_bgr_without_alpha() -> None:
    bgra = np.arange(3 * 4 * 4, dtype=np.uint8).reshape(3, 4, 4)
    cap = ScreenCapture()
    cap._sct = _FakeSct(bgra)
    frame = cap.grab((0, 0, 4, 3))
    assert frame.shape == (3, 4, 3) and frame.dtype == np.uint8
    assert frame.flags["C_CONTIGUOUS"]
    assert np.array_equal(frame, bgra[:, :, :3])
    # 元のバッファとは別の配列（次のキャプチャで書き換わらない）
    assert not np.shares_memory(frame, bgra)


def test_grab_drops_session_after_failure() -> None:
    class _Broken(_FakeSct):
        def grab(self, monitor: dict) -> np.ndarray:
            raise OSError("DC が無効")

    cap = ScreenCapture()
    sct = _Broken(np.zeros((3, 4, 4), dtype=np.uint8))
    cap._sct = sct
    with pytest.raises(OSError):
        cap.grab((0, 0, 4, 3))
    assert sct.closed and cap._sct is None


def test_ocr_warm_up_runs_detection_and_recognition_once() -> None:
    calls: list[str] = []

    class _FakeEngine:
        def __call__(self, image: np.ndarray, **kwargs: object) -> tuple[None, None]:
            assert kwargs.get("use_det") is True and kwargs.get("use_rec") is False
            calls.append("det")
            return None, None

        def text_rec(self, crops: list[np.ndarray]) -> tuple[list[tuple[str, float]], float]:
            calls.append("rec")
            return [("", 0.0) for _ in crops], 0.0

    ocr = OcrEngine(threads=2)
    ocr._engine = _FakeEngine()
    ocr.warm_up()
    assert calls == ["det", "rec"]


def test_cpu_mem_arena_is_enabled_only_inside_the_context() -> None:
    infer_engine = pytest.importorskip("rapidocr_onnxruntime.utils.infer_engine")
    session_cls = infer_engine.OrtInferSession
    original = session_cls.__dict__["_init_sess_opts"]
    assert session_cls._init_sess_opts({}).enable_cpu_mem_arena is False  # RapidOCR の既定
    with cpu_mem_arena_enabled():
        options = session_cls._init_sess_opts({"intra_op_num_threads": 2})
        assert options.enable_cpu_mem_arena is True
        assert options.intra_op_num_threads == 2  # ほかの設定は RapidOCR のまま
    assert session_cls.__dict__["_init_sess_opts"] is original
    assert session_cls._init_sess_opts({}).enable_cpu_mem_arena is False


def test_config_can_turn_mem_arena_off() -> None:
    assert AppConfig().ocr_mem_arena is True
    cfg = AppConfig.from_dict({"ocr_mem_arena": False})
    assert cfg.ocr_mem_arena is False
    assert AppConfig.from_dict(cfg.to_dict()).ocr_mem_arena is False
