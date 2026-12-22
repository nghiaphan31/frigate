#!/usr/bin/env python3
# ==============================================================================
# /usr/local/bin/camera-health-probe.py — Optical & stream health probe (Frigate)
# Runs via camera-health.timer (every 5 min) outside calypso-rt.slice so image
# decoding never risks OOM-killing calypso-sentinel (64 MiB MemoryMax).
# Reads /etc/calypso-gpu.env (CAMERA_HEALTH_MODE=observe|remediate).
# ==============================================================================
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

DEFAULT_CAMERAS = (
    "allee_sur_le_cote",
    "buro",
    "cuisine",
    "jardin_arriere",
    "jardin_devant",
    "piscine_vue_toit",
    "salon",
    "vue_entree",
)

ISSUE_KEYS = (
    "stream_down",
    "frame_frozen",
    "ir_dark_color",
    "blackout",
    "overexposed",
)

# Thresholds calibrated against real snapshots (2026-12-22):
#   - Healthy IR night (all 8 cams after cuisine reboot): luma 60.6–138.7,
#     p95 154–255, rgb_diff 0.00, pct_color 0.00%
#   - Broken IR (cuisine stuck in color day mode): luma 8.4–9.8,
#     p95 13.1–14.9, rgb_diff 16.9–17.8, pct_color 65.8–79.5%
IR_DARK_LUMA_MAX = 25.0
IR_DARK_P95_MAX = 45.0
IR_DARK_RGB_DIFF_MIN = 5.0
IR_DARK_PCT_COLOR_MIN = 20.0

BLACKOUT_LUMA_MAX = 12.0
BLACKOUT_P95_MAX = 25.0
BLACKOUT_STD_MAX = 6.0

OVEREXPOSED_LUMA_MIN = 240.0
OVEREXPOSED_STD_MAX = 15.0

FROZEN_MAD_MAX = 0.05
THUMB_SIZE = (40, 22)

MQTT_TOPIC_HEALTH = "calypso/cameras/health"


def resolve_mode(raw: str | None) -> str:
    """Only explicit 'remediate' activates corrective actions; default to 'observe'."""
    if raw and raw.strip().lower() == "remediate":
        return "remediate"
    return "observe"


def parse_cameras(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return list(DEFAULT_CAMERAS)
    cams = [c.strip() for c in raw.split(",") if c.strip()]
    return cams or list(DEFAULT_CAMERAS)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def compute_image_metrics(
    img: Image.Image,
    prev_thumb_b64: str | None = None,
) -> tuple[dict[str, float], list[str], str]:
    """Compute optical health metrics, raw issue flags, and center thumbnail digest (stdlib + Pillow only)."""
    rgb = img.convert("RGB")
    # Downsample for fast, low-memory pure-Python stats (identical metrics within <0.5).
    w_orig, h_orig = rgb.size
    sample_w = min(w_orig, 320)
    sample_h = max(1, int(round(h_orig * (sample_w / max(1, w_orig)))))
    sample = rgb.resize((sample_w, sample_h), Image.Resampling.BILINEAR) if (sample_w != w_orig) else rgb

    luma_img = sample.convert("L")
    luma_stat = ImageStat.Stat(luma_img)
    mean_luma = float(luma_stat.mean[0])
    std_luma = float(luma_stat.stddev[0])

    hist = luma_img.histogram()
    total_px = sum(hist) or 1
    target_p95 = total_px * 0.95
    cum = 0
    p95_luma = 255.0
    for val, cnt in enumerate(hist):
        cum += cnt
        if cum >= target_p95:
            p95_luma = float(val)
            break

    rgb_bytes = sample.tobytes()
    n_px = len(rgb_bytes) // 3 or 1
    diff_sum = 0
    color_cnt = 0
    for i in range(0, n_px * 3, 3):
        r, g, b = rgb_bytes[i], rgb_bytes[i + 1], rgb_bytes[i + 2]
        d = max(r, g, b) - min(r, g, b)
        diff_sum += d
        if d > 15:
            color_cnt += 1
    mean_rgb_diff = diff_sum / n_px
    pct_color = 100.0 * color_cnt / n_px

    # Center crop excludes top-left OSD clock and bottom-left Tapo logo.
    y0, y1 = int(sample_h * 0.12), int(sample_h * 0.92)
    x0, x1 = int(sample_w * 0.05), int(sample_w * 0.95)
    center = luma_img.crop((x0, y0, x1, y1)) if (y1 > y0 and x1 > x0) else luma_img
    thumb_bytes = center.resize(THUMB_SIZE, Image.Resampling.BILINEAR).tobytes()
    thumb_b64 = base64.b64encode(thumb_bytes).decode("ascii")

    mad_prev: float | None = None
    if prev_thumb_b64:
        try:
            prev_bytes = base64.b64decode(prev_thumb_b64.encode("ascii"))
            if len(prev_bytes) == len(thumb_bytes) and len(thumb_bytes) > 0:
                mad_prev = sum(abs(a - b) for a, b in zip(thumb_bytes, prev_bytes)) / len(thumb_bytes)
        except Exception:
            mad_prev = None

    raw_issues: list[str] = []
    if mad_prev is not None and mad_prev <= FROZEN_MAD_MAX:
        raw_issues.append("frame_frozen")

    if (
        mean_luma < IR_DARK_LUMA_MAX
        and p95_luma < IR_DARK_P95_MAX
        and mean_rgb_diff > IR_DARK_RGB_DIFF_MIN
        and pct_color > IR_DARK_PCT_COLOR_MIN
    ):
        raw_issues.append("ir_dark_color")
    elif mean_luma < BLACKOUT_LUMA_MAX and p95_luma < BLACKOUT_P95_MAX and std_luma < BLACKOUT_STD_MAX:
        raw_issues.append("blackout")
    elif mean_luma > OVEREXPOSED_LUMA_MIN and std_luma < OVEREXPOSED_STD_MAX:
        raw_issues.append("overexposed")

    metrics = {
        "mean_luma": round(mean_luma, 2),
        "p95_luma": round(p95_luma, 2),
        "std_luma": round(std_luma, 2),
        "mean_rgb_diff": round(mean_rgb_diff, 2),
        "pct_color": round(pct_color, 2),
        "mad_prev": round(mad_prev, 3) if mad_prev is not None else -1.0,
    }
    return metrics, raw_issues, thumb_b64


def fetch_stats(frigate_url: str, timeout_s: float = 5.0) -> dict[str, Any]:
    url = f"{frigate_url.rstrip('/')}/api/stats"
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_snapshot(frigate_url: str, cam: str, height: int = 360, timeout_s: float = 5.0) -> Image.Image:
    url = f"{frigate_url.rstrip('/')}/api/{cam}/latest.jpg?h={height}"
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:
        raw = resp.read()
    return Image.open(io.BytesIO(raw))


def evaluate_camera(
    cam: str,
    cam_stats: dict[str, Any] | None,
    img: Image.Image | None,
    prev_cam_state: dict[str, Any] | None,
    prev_thumb_b64: str | None,
    strikes_required: int,
    fetch_error: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    prev_strikes = (prev_cam_state or {}).get("strikes", {})
    camera_fps = float((cam_stats or {}).get("camera_fps", 0.0) or 0.0)
    detection_fps = float((cam_stats or {}).get("detection_fps", 0.0) or 0.0)

    raw_issues: list[str] = []
    metrics: dict[str, float] = {
        "mean_luma": -1.0,
        "p95_luma": -1.0,
        "std_luma": -1.0,
        "mean_rgb_diff": -1.0,
        "pct_color": -1.0,
        "mad_prev": -1.0,
    }
    new_thumb_b64 = prev_thumb_b64

    if fetch_error or img is None or camera_fps <= 0.0:
        raw_issues.append("stream_down")
    else:
        metrics, optical_issues, new_thumb_b64 = compute_image_metrics(img, prev_thumb_b64=prev_thumb_b64)
        raw_issues.extend(optical_issues)

    strikes: dict[str, int] = {}
    confirmed_issues: list[str] = []
    for key in ISSUE_KEYS:
        if key in raw_issues:
            strikes[key] = int(prev_strikes.get(key, 0) or 0) + 1
        else:
            strikes[key] = 0
        if strikes[key] >= strikes_required:
            confirmed_issues.append(key)

    cam_entry = {
        "camera": cam,
        "status": "degraded" if confirmed_issues else "ok",
        "confirmed_fault": bool(confirmed_issues),
        "issues": confirmed_issues,
        "raw_issues": raw_issues,
        "camera_fps": round(camera_fps, 2),
        "detection_fps": round(detection_fps, 2),
        "strikes": strikes,
        **metrics,
    }
    if fetch_error:
        cam_entry["fetch_error"] = fetch_error
    return cam_entry, new_thumb_b64


def run_probe(
    frigate_url: str,
    cameras: list[str],
    state_file: Path,
    thumbs_file: Path,
    mode: str,
    strikes_required: int,
    dry_run: bool = False,
) -> dict[str, Any]:
    prev_state = load_json_safe(state_file)
    prev_cams = prev_state.get("cameras", {}) if isinstance(prev_state.get("cameras"), dict) else {}
    prev_thumbs = load_json_safe(thumbs_file)

    stats_cameras: dict[str, Any] = {}
    stats_error: str | None = None
    try:
        stats = fetch_stats(frigate_url)
        stats_cameras = stats.get("cameras", {}) if isinstance(stats.get("cameras"), dict) else {}
    except Exception as exc:
        stats_error = str(exc)[:160]

    new_cams: dict[str, Any] = {}
    new_thumbs: dict[str, str] = {}
    degraded_cameras: list[str] = []

    for cam in cameras:
        img: Image.Image | None = None
        fetch_err = stats_error
        if not fetch_err:
            try:
                img = fetch_snapshot(frigate_url, cam)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                fetch_err = str(exc)[:160]
        entry, thumb_b64 = evaluate_camera(
            cam=cam,
            cam_stats=stats_cameras.get(cam),
            img=img,
            prev_cam_state=prev_cams.get(cam),
            prev_thumb_b64=prev_thumbs.get(cam),
            strikes_required=strikes_required,
            fetch_error=fetch_err,
        )
        new_cams[cam] = entry
        if thumb_b64:
            new_thumbs[cam] = thumb_b64
        if entry["confirmed_fault"]:
            degraded_cameras.append(cam)

    payload: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "strikes_required": strikes_required,
        "healthy": len(degraded_cameras) == 0,
        "camera_count": len(cameras),
        "degraded_count": len(degraded_cameras),
        "degraded_cameras": degraded_cameras,
        "cameras": new_cams,
    }
    if stats_error:
        payload["stats_error"] = stats_error

    if not dry_run:
        atomic_write_json(state_file, payload)
        atomic_write_json(thumbs_file, new_thumbs)

    return payload


def mqtt_publish(host: str, port: int, user: str, password: str, topic: str, payload: str, retain: bool = False) -> bool:
    cmd = [
        "mosquitto_pub",
        "-h",
        host,
        "-p",
        str(port),
        "-u",
        user,
        "-P",
        password,
        "-t",
        topic,
        "-m",
        payload,
    ]
    if retain:
        cmd.append("-r")
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        return res.returncode == 0
    except Exception as exc:
        print(f"[WARN] mosquitto_pub failed for {topic}: {exc}", file=sys.stderr)
        return False


def publish_ha_discovery(host: str, port: int, user: str, password: str) -> None:
    device = {
        "identifiers": ["calypso_camera_health"],
        "name": "Calypso Camera Health",
        "model": "Frigate Optical Probe",
        "manufacturer": "Calypso Sentinel",
        "sw_version": "1.0.0",
    }
    entries = (
        ("binary_sensor", "ok", "Santé caméras Frigate", "{{ 'ON' if value_json.healthy else 'OFF' }}", "connectivity", "mdi:cctv"),
        ("sensor", "degraded_count", "Caméras Frigate en défaut", "{{ value_json.degraded_count }}", None, "mdi:camera-off"),
        ("sensor", "mode", "Mode surveillance caméras", "{{ value_json.mode }}", None, "mdi:shield-search"),
    )
    for comp, obj_id, name, val_tpl, dev_cls, icon in entries:
        conf: dict[str, Any] = {
            "name": name,
            "object_id": f"calypso_cameras_{obj_id}",
            "unique_id": f"calypso_cameras_{obj_id}",
            "expire_after": 900,
            "state_topic": MQTT_TOPIC_HEALTH,
            "value_template": val_tpl,
            "device": device,
            "icon": icon,
        }
        if obj_id == "degraded_count":
            conf["json_attributes_topic"] = MQTT_TOPIC_HEALTH
        if dev_cls:
            conf["device_class"] = dev_cls
        mqtt_publish(
            host,
            port,
            user,
            password,
            f"homeassistant/{comp}/calypso_cameras/{obj_id}/config",
            json.dumps(conf),
            retain=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe optical and stream health of Frigate cameras.")
    parser.add_argument("--dry-run", action="store_true", help="Do not write state files or publish MQTT.")
    parser.add_argument("--no-mqtt", action="store_true", help="Write state files but skip MQTT publish.")
    parser.add_argument("--frigate-url", default=os.environ.get("CAMERA_HEALTH_FRIGATE_URL", "http://127.0.0.1:5000"))
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path(os.environ.get("CAMERA_HEALTH_STATE_FILE", "/var/lib/calypso-watchdog/camera_health.json")),
    )
    parser.add_argument(
        "--thumbs-file",
        type=Path,
        default=Path(os.environ.get("CAMERA_HEALTH_THUMBS_FILE", "/var/lib/calypso-watchdog/camera_health_thumbs.json")),
    )
    parser.add_argument("--print-json", action="store_true", help="Print resulting JSON payload to stdout.")
    args = parser.parse_args()

    mode = resolve_mode(os.environ.get("CAMERA_HEALTH_MODE", "observe"))
    cameras = parse_cameras(os.environ.get("CAMERA_HEALTH_CAMERAS"))
    strikes_required = max(1, int(os.environ.get("CAMERA_HEALTH_STRIKES_REQUIRED", "3")))

    payload = run_probe(
        frigate_url=args.frigate_url,
        cameras=cameras,
        state_file=args.state_file,
        thumbs_file=args.thumbs_file,
        mode=mode,
        strikes_required=strikes_required,
        dry_run=args.dry_run,
    )

    if not args.dry_run and not args.no_mqtt:
        mqtt_host = os.environ.get("GPU_MQTT_HOST", "192.168.50.125")
        mqtt_port = int(os.environ.get("GPU_MQTT_PORT", "1883"))
        mqtt_user = os.environ.get("MQTT_USER", "mosquitto")
        mqtt_pass = os.environ.get("MQTT_PASS", "mosquitto")
        publish_ha_discovery(mqtt_host, mqtt_port, mqtt_user, mqtt_pass)
        mqtt_publish(mqtt_host, mqtt_port, mqtt_user, mqtt_pass, MQTT_TOPIC_HEALTH, json.dumps(payload), retain=True)

    if args.print_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = "OK" if payload["healthy"] else f"DEGRADED({','.join(payload['degraded_cameras'])})"
        print(f"[camera-health] mode={mode} status={status} cameras={payload['camera_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
