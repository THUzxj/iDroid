#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unified test runner wiring Android UI exploration / regression tools (Fastbot, Kea2,
Maestro, or custom commands) to iDroid's opt-in AX bridge and host-side log oracle.

Workflow:
  1. Records pre-run ikernel.log / gpu-host.log byte offsets as a clean baseline.
  2. Optionally enables the opt-in AX bridge flags for the duration of the run and
     restores the previous state in a finally block (default-off guarantee).
  3. Runs the selected tool (or prints the exact command with --dry-run).
  4. Captures post-run screenshot, Android UIAutomator XML, and incremental log oracle
     report under work/explore/<run-id>/ (git-ignored).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from bridge_ctl import (
    dump_android_hierarchy,
    enable_bridge,
    query_status,
    restart_panel,
    restore_flags,
)
from log_oracle import (
    adb_base_cmd,
    adb_read_from_offset,
    analyze_logs,
    capture_adb_baseline,
    detect_app_device,
    render_markdown,
    write_evidence,
    _remote_log_paths,
)


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIGS_DIR = SCRIPT_DIR / "configs"
REPO_ROOT = SCRIPT_DIR.parent.parent


def build_tool_command(
    tool: str,
    args: argparse.Namespace,
    out_dir: Path,
) -> List[str]:
    """Build the argv for the chosen Android UI test tool."""
    serial = args.serial or os.environ.get("ANDROID_SERIAL")

    if tool == "fastbot":
        # Standard Android Fastbot invocation over adb shell CLASSPATH.
        classpath = (
            "/sdcard/monkeyq.jar:/sdcard/framework.jar:/sdcard/fastbot-thirdpart.jar"
        )
        remote_cmd = (
            f"CLASSPATH={classpath} exec app_process /system/bin "
            f"com.android.commands.monkey.Monkey "
            f"-p dev.idroid.panel --agent reuseq "
            f"--running-minutes {args.minutes} --throttle {args.throttle_ms} -v -v"
        )
        return adb_base_cmd(serial) + ["shell", remote_cmd]

    if tool == "maestro":
        flow = str(args.flow or (CONFIGS_DIR / "maestro-ios-smoke.yaml"))
        cmd = ["maestro"]
        if serial:
            cmd.extend(["--device", serial])
        cmd.extend(["test", flow])
        return cmd

    if tool == "kea2":
        prop = str(args.property_file or (CONFIGS_DIR / "kea2_ios_properties.py"))
        cmd = [
            "kea2",
            "run",
            "-p",
            "dev.idroid.panel",
            "-f",
            prop,
            "-t",
            str(args.minutes * 60),
            "-o",
            str(out_dir / "kea2"),
        ]
        if serial:
            cmd.extend(["-d", serial])
        return cmd

    if tool == "custom":
        if not args.cmd:
            raise ValueError("--tool custom requires --cmd '<command>'")
        return shlex.split(args.cmd)

    raise ValueError(f"unsupported tool: {tool}")


def capture_screenshot(out_path: Path, serial: Optional[str] = None) -> bool:
    cmd = adb_base_cmd(serial) + ["exec-out", "screencap", "-p"]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        if res.returncode == 0 and res.stdout.startswith(b"\x89PNG"):
            out_path.write_bytes(res.stdout)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run Fastbot / Kea2 / Maestro / custom UI tests against iDroid with log oracle"
    )
    p.add_argument(
        "--tool",
        choices=("fastbot", "kea2", "maestro", "custom"),
        required=True,
        help="UI automation / exploration tool to invoke",
    )
    p.add_argument(
        "--target",
        choices=("app", "shell"),
        default=os.environ.get("IDROID_TARGET", "app"),
        help="iDroid runtime target for log oracle & bridge flags (default: app)",
    )
    p.add_argument("--serial", help="Android device serial (default: ANDROID_SERIAL)")
    p.add_argument("--minutes", type=int, default=5, help="Duration in minutes for Fastbot/Kea2")
    p.add_argument("--throttle-ms", type=int, default=500, help="Event throttle in ms for Fastbot")
    p.add_argument("--flow", type=Path, help="Maestro YAML flow path")
    p.add_argument("--property-file", type=Path, help="Kea2 property script path")
    p.add_argument("--cmd", help="Command string when --tool custom is selected")
    p.add_argument("--out", type=Path, help="Output directory (default: work/explore/<timestamp>-<tool>)")
    p.add_argument(
        "--enable-bridge",
        action="store_true",
        help="Ensure opt-in AX bridge flags are set for this run (restores prior state on exit)",
    )
    p.add_argument(
        "--keep-enabled",
        action="store_true",
        help="Do not restore AX bridge flags on exit when --enable-bridge was used",
    )
    p.add_argument(
        "--restart-guest",
        action="store_true",
        help="Restart dev.idroid.panel and wait for live bridged iOS nodes when the bridge is not yet active",
    )
    p.add_argument(
        "--wait-bridge-sec",
        type=int,
        default=45,
        help="Max seconds to wait for ax.sock and bridged Android nodes after --restart-guest",
    )
    p.add_argument(
        "--allow-unbridged",
        action="store_true",
        help="Skip pre-run bridged-tree readiness verification (e.g. for custom non-UI checks)",
    )
    p.add_argument(
        "--push-fastbot-blacklist",
        action="store_true",
        help="Push configs/fastbot-max.widget.black and fastbot-max.config to /sdcard/ before Fastbot",
    )
    p.add_argument("--dry-run", action="store_true", help="Print the planned command without executing")
    p.add_argument("--fail-on-warning", action="store_true", help="Fail exit code on warning-level log findings")
    return p


def check_bridge_readiness(
    target: str, serial: Optional[str] = None
) -> Tuple[bool, str, Dict[str, object]]:
    """Verify the guest daemon socket is live and Android UIAutomator sees bridged iOS nodes."""
    st = query_status(target, serial=serial)
    if not st.get("guest_bin"):
        return (
            False,
            f"idroid-axbridge binary missing; run scripts/build-axbridge.sh && "
            f"IDROID_TARGET={target} scripts/install-axbridge.sh",
            st,
        )
    if not st.get("launchd_job") or not st.get("guest_sock"):
        return (
            False,
            "guest accessibility bridge is not active yet (launchd job or ax.sock missing); "
            "restart the guest so GuestFiles/fwprep job registers dev.idroid.axbridge "
            "(or re-run with --restart-guest on app target)",
            st,
        )
    try:
        _, summary = dump_android_hierarchy(serial=serial)
    except Exception as exc:  # noqa: BLE001
        return False, f"uiautomator dump failed while checking bridge readiness: {exc}", st
    bridged = int(summary.get("bridged_ios_nodes", 0))
    if bridged <= 0:
        return (
            False,
            "Android accessibility hierarchy contains 0 bridged iOS nodes "
            "(ensure dev.idroid.panel is in foreground and booted with files/ax-bridge enabled)",
            {"status": st, "ui_summary": summary},
        )
    return True, f"bridge ready ({bridged} bridged iOS nodes)", {"status": st, "ui_summary": summary}


def ensure_bridge_ready(args: argparse.Namespace) -> Tuple[bool, str]:
    ready, reason, _ = check_bridge_readiness(args.target, serial=args.serial)
    if ready:
        return True, reason
    if not args.restart_guest or args.target != "app":
        return False, reason

    print("[explore] bridge not active; restarting dev.idroid.panel and waiting...", flush=True)
    restart_panel(serial=args.serial)
    deadline = time.monotonic() + max(5, args.wait_bridge_sec)
    last_reason = reason
    while time.monotonic() < deadline:
        time.sleep(3.0)
        ready, last_reason, _ = check_bridge_readiness(args.target, serial=args.serial)
        if ready:
            return True, last_reason
    return False, f"timed out waiting for active bridge after restart: {last_reason}"


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = args.out or (REPO_ROOT / "work" / "explore" / f"{stamp}-{args.tool}")
    cmd = build_tool_command(args.tool, args, out_dir)

    if args.dry_run:
        info = {
            "tool": args.tool,
            "target": args.target,
            "out_dir": str(out_dir),
            "command": cmd,
            "executable_in_path": shutil.which(cmd[0]) is not None,
        }
        print(json.dumps(info, indent=2))
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    prior_state: Optional[Dict[str, object]] = None
    prior_model: Optional[str] = None
    restore_needed = False
    baseline: Optional[Dict[str, object]] = None
    tool_rc = 0

    try:
        if args.enable_bridge:
            prior_state = query_status(args.target, serial=args.serial)
            prior_model = (
                str(prior_state.get("device_model", "")) if args.target == "app" else None
            )
            needs_change = (
                not prior_state.get("opt_in_active")
                or not prior_state.get("guest_flag")
                or bool(prior_state.get("mock_flag"))
            )
            if needs_change:
                # Arm cleanup before modifying any device flags so partial failures still restore.
                restore_needed = True
                enable_bridge(
                    args.target, serial=args.serial, device_model=prior_model
                )

        if not args.allow_unbridged and (args.enable_bridge or args.tool != "custom"):
            ready, reason = ensure_bridge_ready(args)
            if not ready:
                print(f"[explore] error: {reason}", file=sys.stderr)
                return 3
            print(f"[explore] {reason}", flush=True)

        baseline = capture_adb_baseline(
            args.target, serial=args.serial, device_model=prior_model
        )
        (out_dir / "baseline.json").write_text(
            json.dumps(baseline, indent=2) + "\n", encoding="utf-8"
        )

        if args.tool == "fastbot" and args.push_fastbot_blacklist:
            bl = CONFIGS_DIR / "fastbot-max.widget.black"
            cfg = CONFIGS_DIR / "fastbot-max.config"
            subprocess.run(
                adb_base_cmd(args.serial) + ["push", str(bl), "/sdcard/max.widget.black"],
                check=True,
                timeout=20,
            )
            if cfg.is_file():
                subprocess.run(
                    adb_base_cmd(args.serial) + ["push", str(cfg), "/sdcard/max.config"],
                    check=True,
                    timeout=20,
                )

        print(f"[explore] running: {' '.join(shlex.quote(x) for x in cmd)}", flush=True)
        with (out_dir / "tool.log").open("wb") as log_fh:
            proc = subprocess.run(cmd, stdout=log_fh, stderr=subprocess.STDOUT)
            tool_rc = proc.returncode
    finally:
        if restore_needed and not args.keep_enabled and prior_state is not None:
            restore_flags(
                args.target, prior_state, serial=args.serial, device_model=prior_model
            )

    # Capture post-run artifacts (best-effort so log oracle always runs).
    capture_screenshot(out_dir / "post-run.png", serial=args.serial)
    try:
        _, tree_summary = dump_android_hierarchy(
            serial=args.serial, out_path=out_dir / "post-run-ui.xml"
        )
        (out_dir / "post-run-ui-summary.json").write_text(
            json.dumps(tree_summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 - best-effort diagnostic capture
        print(f"[explore] warning: uiautomator dump failed: {exc}", file=sys.stderr)

    # Incremental log oracle over bytes appended during the run.
    assert baseline is not None
    model = str(baseline.get("device_model", "")) if args.target == "app" else ""
    ik_path, gpu_path = _remote_log_paths(args.target, device_model=model)
    ik_text, ik_bytes, ik_exists = adb_read_from_offset(
        args.target, ik_path, offset=int(baseline.get("ikernel_offset", 0)), serial=args.serial
    )
    gpu_text, gpu_bytes, _gpu_exists = adb_read_from_offset(
        args.target, gpu_path, offset=int(baseline.get("gpu_offset", 0)), serial=args.serial
    )
    missing_logs = [] if ik_exists else [ik_path]
    report = analyze_logs(
        ikernel_text=ik_text,
        gpu_text=gpu_text,
        ikernel_bytes=ik_bytes,
        gpu_bytes=gpu_bytes,
        missing_logs=missing_logs,
    )
    write_evidence(report, out_dir)
    print(render_markdown(report))
    print(f"[explore] artifacts saved to {out_dir}")

    if report.has_failures(fail_on_warning=args.fail_on_warning):
        return 2
    return tool_rc


if __name__ == "__main__":
    raise SystemExit(main())
