"""Unit tests for gpu/camera-health-probe.py optical & stream health checks."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

PROBE_PATH = Path(__file__).resolve().parent.parent / "gpu" / "camera-health-probe.py"
REAL_SCRATCH = Path(
    "/home/nghia-phan/.gemini/antigravity-cli/brain/c4f80626-4a0a-4c21-a17f-fa27043ad42f/scratch"
)


def _load_probe():
    spec = importlib.util.spec_from_file_location("camera_health_probe", PROBE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_rgb_image(r: int, g: int, b: int, noise: int = 0, seed: int = 0, grayscale: bool = False) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = np.empty((180, 320, 3), dtype=np.int16)
    arr[:, :, 0] = r
    arr[:, :, 1] = g
    arr[:, :, 2] = b
    if noise > 0:
        if grayscale:
            delta = rng.integers(-noise, noise + 1, size=(180, 320, 1))
            arr += delta
        else:
            arr += rng.integers(-noise, noise + 1, size=arr.shape)
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")


def test_resolve_mode_defaults_safely_to_observe() -> None:
    probe = _load_probe()
    assert probe.resolve_mode(None) == "observe"
    assert probe.resolve_mode("") == "observe"
    assert probe.resolve_mode("observe") == "observe"
    assert probe.resolve_mode("DRY_RUN") == "observe"
    assert probe.resolve_mode("remediate") == "remediate"
    assert probe.resolve_mode("  REMEDIATE ") == "remediate"


def test_compute_image_metrics_detects_ir_dark_color_and_ignores_lit_color() -> None:
    probe = _load_probe()

    # Broken IR signature (mirrors cuisine.jpg: dark magenta cast)
    broken = _make_rgb_image(13, 3, 21, noise=3, seed=1)
    metrics, issues, _ = probe.compute_image_metrics(broken)
    assert "ir_dark_color" in issues
    assert metrics["mean_luma"] < 25.0
    assert metrics["mean_rgb_diff"] > 5.0

    # Healthy IR night scene (grayscale B&W)
    healthy_ir = _make_rgb_image(110, 110, 110, noise=30, seed=2, grayscale=True)
    metrics_ir, issues_ir, _ = probe.compute_image_metrics(healthy_ir)
    assert issues_ir == []
    assert metrics_ir["mean_rgb_diff"] == 0.0

    # Room with lights ON at night (color, bright) -> must NOT trigger IR fault
    lit_color = _make_rgb_image(140, 120, 95, noise=25, seed=3)
    _, issues_lit, _ = probe.compute_image_metrics(lit_color)
    assert issues_lit == []


def test_compute_image_metrics_blackout_overexposed_and_frozen_ignores_osd() -> None:
    probe = _load_probe()

    # Blackout
    black = _make_rgb_image(2, 2, 2)
    _, issues_black, _ = probe.compute_image_metrics(black)
    assert "blackout" in issues_black

    # Overexposed
    white = _make_rgb_image(252, 252, 252)
    _, issues_white, _ = probe.compute_image_metrics(white)
    assert "overexposed" in issues_white

    # Frozen frame detection must ignore top-left OSD clock changes
    base = _make_rgb_image(100, 100, 100, noise=20, seed=10)
    _, _, thumb1 = probe.compute_image_metrics(base)

    arr2 = np.asarray(base).copy()
    arr2[0:15, 0:90, :] = 255  # Change top-left OSD clock area only
    img2 = Image.fromarray(arr2, mode="RGB")
    _, issues_frozen, _ = probe.compute_image_metrics(img2, prev_thumb_b64=thumb1)
    assert "frame_frozen" in issues_frozen

    # Different scene resets frozen flag
    moved = _make_rgb_image(130, 130, 130, noise=20, seed=11)
    _, issues_moved, _ = probe.compute_image_metrics(moved, prev_thumb_b64=thumb1)
    assert "frame_frozen" not in issues_moved


def test_strikes_escalation_and_recovery_reset(tmp_path: Path) -> None:
    probe = _load_probe()
    state_file = tmp_path / "camera_health.json"
    thumbs_file = tmp_path / "camera_health_thumbs.json"
    broken = _make_rgb_image(13, 3, 21, noise=3, seed=5)
    healthy = _make_rgb_image(110, 110, 110, noise=25, seed=6)
    fake_stats = {"cameras": {"cuisine": {"camera_fps": 10.0, "detection_fps": 0.0}}}

    with mock.patch.object(probe, "fetch_stats", return_value=fake_stats), mock.patch.object(
        probe, "fetch_snapshot", return_value=broken
    ):
        p1 = probe.run_probe("http://127.0.0.1:5000", ["cuisine"], state_file, thumbs_file, "observe", 3)
        assert p1["healthy"] is True
        assert p1["cameras"]["cuisine"]["strikes"]["ir_dark_color"] == 1

        p2 = probe.run_probe("http://127.0.0.1:5000", ["cuisine"], state_file, thumbs_file, "observe", 3)
        assert p2["healthy"] is True
        assert p2["cameras"]["cuisine"]["strikes"]["ir_dark_color"] == 2

        p3 = probe.run_probe("http://127.0.0.1:5000", ["cuisine"], state_file, thumbs_file, "observe", 3)
        assert p3["healthy"] is False
        assert p3["degraded_cameras"] == ["cuisine"]
        assert "ir_dark_color" in p3["cameras"]["cuisine"]["issues"]

    # Recovery clears fault and resets strike counter
    with mock.patch.object(probe, "fetch_stats", return_value=fake_stats), mock.patch.object(
        probe, "fetch_snapshot", return_value=healthy
    ):
        p4 = probe.run_probe("http://127.0.0.1:5000", ["cuisine"], state_file, thumbs_file, "observe", 3)
        assert p4["healthy"] is True
        assert p4["cameras"]["cuisine"]["strikes"]["ir_dark_color"] == 0


def test_real_incident_snapshots_if_available() -> None:
    """Validate thresholds against the actual 2026-12-22 incident captures when present."""
    broken_path = REAL_SCRATCH / "cuisine.jpg"
    fixed_path = REAL_SCRATCH / "cuisine_after_reboot.jpg"
    rear_path = REAL_SCRATCH / "jardin_arriere.jpg"
    if not (broken_path.exists() and fixed_path.exists() and rear_path.exists()):
        return

    probe = _load_probe()
    _, broken_issues, _ = probe.compute_image_metrics(Image.open(broken_path))
    assert "ir_dark_color" in broken_issues

    _, fixed_issues, _ = probe.compute_image_metrics(Image.open(fixed_path))
    assert fixed_issues == []

    _, rear_issues, _ = probe.compute_image_metrics(Image.open(rear_path))
    assert rear_issues == []
