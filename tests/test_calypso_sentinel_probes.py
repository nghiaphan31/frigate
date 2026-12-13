"""Unit tests for Calypso Sentinel I/O drift, RAID6, dirty-page, and headless agy probes."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path
from unittest import mock

SENTINEL_PATH = Path(__file__).resolve().parent.parent / "gpu" / "calypso-sentinel"


def _load_sentinel():
    loader = importlib.machinery.SourceFileLoader("calypso_sentinel", str(SENTINEL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_probe_io_drift_clean_and_regressed(tmp_path: Path) -> None:
    sentinel = _load_sentinel()

    sys_block = tmp_path / "sys_block"
    sys_btrfs = tmp_path / "sys_btrfs"
    vm_dirty = tmp_path / "dirty_bytes"
    vm_dirty.write_text("134217728\n", encoding="utf-8")

    for dev in ("md127", "dm-0", "dm-1"):
        bdi = sys_block / dev / "bdi"
        bdi.mkdir(parents=True)
        (bdi / "strict_limit").write_text("1\n", encoding="utf-8")
        (bdi / "max_ratio").write_text("50\n", encoding="utf-8")

    btrfs_bdi = sys_btrfs / "4e6aa731-uuid" / "bdi"
    btrfs_bdi.mkdir(parents=True)
    (btrfs_bdi / "strict_limit").write_text("1\n", encoding="utf-8")
    (btrfs_bdi / "max_ratio").write_text("50\n", encoding="utf-8")

    for sd in ("sda", "sdb", "sdc", "sdd", "sde"):
        q = sys_block / sd / "queue"
        q.mkdir(parents=True)
        (q / "scheduler").write_text("none mq-deadline [bfq]\n", encoding="utf-8")

    with mock.patch.object(sentinel, "run_cmd", return_value=(0, "TimersMonotonic=\nPersistent=no")):
        ok, issues = sentinel.probe_io_drift(
            "cas-batch.slice",
            sys_block_dir=sys_block,
            sys_btrfs_dir=sys_btrfs,
            vm_dirty_bytes_path=vm_dirty,
            check_timer=True,
        )
        assert ok is True
        assert issues == []

        # Introduce drift across every layer
        (sys_block / "md127" / "bdi" / "strict_limit").write_text("0\n", encoding="utf-8")
        (btrfs_bdi / "max_ratio").write_text("100\n", encoding="utf-8")
        vm_dirty.write_text("268435456\n", encoding="utf-8")
        (sys_block / "sda" / "queue" / "scheduler").write_text("[mq-deadline] bfq\n", encoding="utf-8")

    with mock.patch.object(sentinel, "run_cmd", return_value=(0, "TimersMonotonic={ OnBootSec=5min }\nPersistent=yes")):
        ok, issues = sentinel.probe_io_drift(
            "system.slice",
            cas_web_cgroup_parent="system.slice",
            sys_block_dir=sys_block,
            sys_btrfs_dir=sys_btrfs,
            vm_dirty_bytes_path=vm_dirty,
            check_timer=True,
        )
        assert ok is False
        assert "cas_core_cgroup:system.slice" in issues
        assert "cas_web_cgroup:system.slice" in issues
        assert "vm.dirty_bytes:268435456" in issues
        assert "bdi_strict_limit:md127=0" in issues
        assert "bdi_max_ratio:btrfs:4e6aa731=100" in issues
        assert "scheduler:sda!=bfq" in issues
        assert "exiftool_timer:monotonic_drift" in issues
        assert "exiftool_timer:persistent=yes" in issues


def test_probe_agy_health_detects_symlink_and_missing_env(tmp_path: Path) -> None:
    sentinel = _load_sentinel()

    target = tmp_path / "agy_bin"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)

    good_wrapper = tmp_path / "agy_good"
    good_wrapper.write_text("#!/usr/bin/env bash\nexport AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1\nexec /bin/true\n", encoding="utf-8")
    good_wrapper.chmod(0o755)

    bad_symlink = tmp_path / "agy_sym"
    bad_symlink.symlink_to(target)

    proc_dir = tmp_path / "proc"
    pid_dir = proc_dir / "12345"
    pid_dir.mkdir(parents=True)
    (pid_dir / "cmdline").write_bytes(b"/home/nghia-phan/.gemini/bin/agy\x00remote-control\x00serve\x00")
    (pid_dir / "environ").write_bytes(b"PATH=/usr/bin\x00AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1\x00")
    (pid_dir / "stat").write_text("12345 (agy) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0\n", encoding="utf-8")

    uid = os.getuid()
    fake_pwd = mock.MagicMock(pw_uid=uid)
    with mock.patch("pwd.getpwnam", return_value=fake_pwd), mock.patch.object(
        sentinel, "run_cmd", return_value=(0, "active")
    ):
        ok, issues = sentinel.probe_agy_health(
            wrappers=(str(good_wrapper),),
            users=("nghia-phan",),
            proc_dir=proc_dir,
        )
        assert ok is True
        assert issues == []

        # Now break symlink and environ
        (pid_dir / "environ").write_bytes(b"PATH=/usr/bin\x00")
        ok, issues = sentinel.probe_agy_health(
            wrappers=(str(bad_symlink),),
            users=("nghia-phan",),
            proc_dir=proc_dir,
        )
        assert ok is False
        assert f"agy_wrapper_symlink:{bad_symlink}" in issues
        assert "agy_proc_missing_env:nghia-phan:pid=12345" in issues


def test_probe_mdstat_regex_and_live_host_probes() -> None:
    sentinel = _load_sentinel()
    d_count, d_comms, exif_count = sentinel.probe_d_state_procs()
    assert isinstance(d_count, int)
    assert isinstance(d_comms, list)
    assert isinstance(exif_count, int)

    load1, swap_gib, dirty_mb, wb_mb = sentinel.probe_swap_and_load()
    assert load1 >= 0.0
    assert swap_gib >= 0.0
    assert dirty_mb >= 0.0
    assert wb_mb >= 0.0

    # Verify live host IO drift check passes on current Calypso state (skip timer if unprivileged)
    ok, issues = sentinel.probe_io_drift("cas-batch.slice", check_timer=False)
    assert ok is True, f"Unexpected live host IO drift: {issues}"


def test_probe_nfs_detects_degraded_and_resync(tmp_path: Path) -> None:
    sentinel = _load_sentinel()
    mdstat_file = tmp_path / "mdstat"
    mdstat_file.write_text(
        "md127 : active raid6 sda5[4] sdd5[2] sde5[3] sdb5[1]\n"
        "      15618390912 blocks super 1.2 level 6 [4/3] [UU_U]\n"
        "      [>....................]  recovery =  1.2% (100/1000)\n",
        encoding="utf-8",
    )
    orig_path = sentinel.Path

    def _patched_path(p):
        if p == "/proc/mdstat":
            return mdstat_file
        return orig_path(p)

    with mock.patch.object(sentinel, "is_storage_pool_ready", return_value=True), mock.patch.object(
        sentinel.os, "stat"
    ), mock.patch.object(sentinel, "Path", side_effect=_patched_path):
        ok, _rtt, degraded, sync_action = sentinel.probe_nfs()
        assert ok is True
        assert degraded is True
        assert sync_action == "recovery"


def test_probe_cas_core_deep_respects_skip_workers(tmp_path: Path) -> None:
    sentinel = _load_sentinel()
    skip_file = tmp_path / "skip_workers"
    skip_file.write_text("# manual pause\ncas-vector-worker\n", encoding="utf-8")

    web_out = "\n".join(f"{w:24s} RUNNING   pid 101, uptime 0:10:00" for w in sentinel.CAS_WEB_PROGRAMS)
    wrk_out = "\n".join(
        f"{w:24s} {'STOPPED' if w == 'cas-vector-worker' else 'RUNNING'}   pid 123, uptime 0:10:00"
        for w in sentinel.CAS_WORKER_PROGRAMS
    )

    fake_state = mock.MagicMock(cas_workers_paused=False, last_cas_worker_restart_ts=0.0)

    def _fake_run_cmd(cmd, timeout_s=5):
        if cmd[:2] == ["docker", "inspect"]:
            if cmd[-1] == "cas-web":
                return 0, "running|healthy|calypso-interactive.slice"
            return 0, "running|healthy|cas-batch.slice"
        if cmd[:2] == ["docker", "exec"] and "status" in cmd:
            if cmd[2] == "cas-web":
                return 0, web_out
            return 3, wrk_out
        raise AssertionError(f"Unexpected command called (restart should be skipped): {cmd}")

    with mock.patch.object(sentinel, "SKIP_WORKERS_FILE", skip_file), mock.patch.object(
        sentinel, "state", fake_state
    ), mock.patch.object(sentinel, "run_cmd", side_effect=_fake_run_cmd):
        ok, unhealthy, wrk_cg, web_cg = sentinel.probe_cas_core_deep()
        assert ok is True
        assert unhealthy == []
        assert wrk_cg == "cas-batch.slice"
        assert web_cg == "calypso-interactive.slice"

    # Without skip_workers file, STOPPED cas-vector-worker is flagged unhealthy & restarted in cas-worker
    missing_skip = tmp_path / "nonexistent_skip_workers"
    calls = []

    def _fake_run_cmd_no_skip(cmd, timeout_s=5):
        calls.append(cmd)
        if cmd[:2] == ["docker", "inspect"]:
            if cmd[-1] == "cas-web":
                return 0, "running|healthy|calypso-interactive.slice"
            return 0, "running|healthy|cas-batch.slice"
        if cmd[:2] == ["docker", "exec"] and "status" in cmd:
            if cmd[2] == "cas-web":
                return 0, web_out
            return 3, wrk_out
        return 0, "restarted"

    with mock.patch.object(sentinel, "SKIP_WORKERS_FILE", missing_skip), mock.patch.object(
        sentinel, "state", fake_state
    ), mock.patch.object(sentinel, "run_cmd", side_effect=_fake_run_cmd_no_skip):
        ok, unhealthy, _, _ = sentinel.probe_cas_core_deep()
        assert ok is False
        assert unhealthy == ["cas-vector-worker:STOPPED"]
        assert any("restart" in cmd and "cas-worker" in cmd and "/app/docker/cas-core/supervisord.worker.conf" in cmd for cmd in calls)


def test_expected_immich_microservices_registered() -> None:
    sentinel = _load_sentinel()
    assert "cas-immich-microservices" in sentinel.EXPECTED_DOCKER_CONTAINERS
    assert "cas-immich-microservices" in sentinel.STORAGE_DEPENDENT_CONTAINERS


def test_probe_broker_governance_prunes_stale_leases_and_checks_slices(tmp_path: Path) -> None:
    import json
    sentinel = _load_sentinel()
    locks = tmp_path / "calypso-locks"
    locks.mkdir()
    os.chmod(locks, 0o2775)
    cg = tmp_path / "cgroup"
    for sl in ("calypso-rt.slice", "calypso-interactive.slice", "calypso-llm.slice", "cas-batch.slice"):
        (cg / sl).mkdir(parents=True)
    proc = tmp_path / "proc"
    proc.mkdir()

    ledger = locks / "gpu-ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "leases": [
                    {
                        "workload": "dead-job",
                        "pid": 888888,
                        "proc_starttime": "123",
                        "vram_mb": 4096,
                        "acquired_at": "2026-12-13T18:00:00+00:00",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ok, issues = sentinel.probe_broker_governance(
        locks_dir=locks,
        cgroup_root=cg,
        proc_dir=proc,
        check_systemd=False,
        now_ts=1797188400.0,  # ~2026-12-13T19:00:00Z -> >60s old
    )
    assert ok is False
    assert "gpu_ledger_pruned_stale:dead-job:888888" in issues
    assert json.loads(ledger.read_text(encoding="utf-8"))["leases"] == []

    # Re-run now that stale lease was pruned -> clean
    ok2, issues2 = sentinel.probe_broker_governance(
        locks_dir=locks,
        cgroup_root=cg,
        proc_dir=proc,
        check_systemd=False,
        now_ts=1797188400.0,
    )
    assert ok2 is True
    assert issues2 == []


def test_probe_broker_governance_hierarchical_systemd_slices(tmp_path: Path) -> None:
    sentinel = _load_sentinel()
    locks = tmp_path / "calypso-locks"
    locks.mkdir()
    os.chmod(locks, 0o2775)
    cg = tmp_path / "cgroup"
    for parent, sl in (
        ("calypso.slice", "calypso-rt.slice"),
        ("calypso.slice", "calypso-interactive.slice"),
        ("calypso.slice", "calypso-llm.slice"),
        ("cas.slice", "cas-batch.slice"),
    ):
        (cg / parent / sl).mkdir(parents=True)
    ok, issues = sentinel.probe_broker_governance(
        locks_dir=locks,
        cgroup_root=cg,
        proc_dir=tmp_path / "proc",
        check_systemd=False,
    )
    assert ok is True
    assert issues == []
