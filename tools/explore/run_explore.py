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
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from bridge_ctl import disable_bridge, dump_android_hierarchy, enable_bridge, query_status
from log_oracle import (
    adb_base_cmd,
    adb_read_from_offset,
    analyze_logs,
    capture_adb_baseline,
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
        help="Do not disable AX bridge flags on exit when --enable-bridge was used",
    )
    p.add_argument(
        "--push-fastbot-blacklist",
        action="store_true",
        help="Push configs/fastbot-max.widget.black to /sdcard/max.widget.black before Fastbot",
    )
    p.add_argument("--dry-run", action="store_true", help="Print the planned command without executing")
    p.add_argument("--fail-on-warning", action="store_true", help="Fail exit code on warning-level log findings")
    return p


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
    if args.enable_bridge:
        prior_state = query_status(args.target, serial=args.serial)
        if not prior_state.get("opt_in_active"):
            enable_bridge(args.target, serial=args.serial)

    baseline = capture_adb_baseline(args.target, serial=args.serial)
    (out_dir / "baseline.json").write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")

    tool_rc = 0
    try:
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
        if (
            args.enable_bridge
            and not args.keep_enabled
            and prior_state is not None
            and not prior_state.get("opt_in_active")
        ):
            disable_bridge(args.target, serial=args.serial)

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
    ik_path, gpu_path = _remote_log_paths(args.target)
    ik_text, ik_bytes = adb_read_from_offset(
        args.target, ik_path, offset=baseline["ikernel_offset"], serial=args.serial
    )
    gpu_text, gpu_bytes = adb_read_from_offset(
        args.target, gpu_path, offset=baseline["gpu_offset"], serial=args.serial
    )
    report = analyze_logs(
        ikernel_text=ik_text,
        gpu_text=gpu_text,
        ikernel_bytes=ik_bytes,
        gpu_bytes=gpu_bytes,
    )
    write_evidence(report, out_dir)
    print(render_markdown(report))
    print(f"[explore] artifacts saved to {out_dir}")

    if report.has_failures(fail_on_warning=args.fail_on_warning):
        return 2
    return tool_rc


if __name__ == "__main__":
    raise SystemExit(main())
