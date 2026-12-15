#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Developer control CLI for iDroid's opt-in iOS accessibility bridge.

Normal non-developer users never enable these flags and incur zero overhead.
Developers/testers use this script over adb to:
  - inspect bridge status (flags, binary, launchd job, Unix socket)
  - enable / disable opt-in test mode cleanly
  - dump the exposed Android UIAutomator hierarchy and summarize bridged iOS nodes
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from log_oracle import adb_base_cmd


def _run_adb(
    args: Sequence[str],
    serial: Optional[str] = None,
    timeout: int = 30,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    cmd = adb_base_cmd(serial) + list(args)
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"adb {' '.join(args)} failed ({res.returncode}): {err}")
    return res


def _run_target_sh(
    target: str,
    script: str,
    serial: Optional[str] = None,
    timeout: int = 30,
    check: bool = True,
) -> str:
    if target == "app":
        # Avoid fragile nested quoting by passing the shell command via stdin to `sh`.
        cmd = adb_base_cmd(serial) + ["shell", "run-as", "dev.idroid.panel", "sh"]
    else:
        cmd = adb_base_cmd(serial) + ["shell", "sh"]
    res = subprocess.run(
        cmd,
        input=(script + "\n").encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"target sh failed ({res.returncode}): {err}")
    return res.stdout.decode("utf-8", errors="replace")


def _paths(target: str) -> Dict[str, str]:
    if target == "app":
        return {
            "app_flag": "files/ax-bridge",
            "mock_flag": "files/ax-bridge-mock",
            "guest_flag": "files/root/private/var/idroid/ax-bridge-enabled",
            "guest_bin": "files/root/usr/libexec/idroid-axbridge",
            "guest_sock": "files/root/private/var/idroid/ax.sock",
            "launchd_plist": "files/root/System/Library/xpc/launchd.plist",
        }
    return {
        "app_flag": "/data/local/tmp/idroid/ax-bridge",
        "mock_flag": "/data/local/tmp/idroid/ax-bridge-mock",
        "guest_flag": "/data/local/tmp/idroid/root/private/var/idroid/ax-bridge-enabled",
        "guest_bin": "/data/local/tmp/idroid/root/usr/libexec/idroid-axbridge",
        "guest_sock": "/data/local/tmp/idroid/root/private/var/idroid/ax.sock",
        "launchd_plist": "/data/local/tmp/idroid/root/System/Library/xpc/launchd.plist",
    }


def query_status(target: str, serial: Optional[str] = None) -> Dict[str, object]:
    p = _paths(target)
    script = "\n".join(
        [
            f'[ -e "{p["app_flag"]}" ] && echo "app_flag=1" || echo "app_flag=0"',
            f'[ -e "{p["mock_flag"]}" ] && echo "mock_flag=1" || echo "mock_flag=0"',
            f'[ -e "{p["guest_flag"]}" ] && echo "guest_flag=1" || echo "guest_flag=0"',
            f'[ -x "{p["guest_bin"]}" ] && echo "guest_bin=1" || echo "guest_bin=0"',
            f'[ -S "{p["guest_sock"]}" ] && echo "guest_sock=1" || echo "guest_sock=0"',
            f'grep -qa "dev.idroid.axbridge" "{p["launchd_plist"]}" 2>/dev/null '
            '&& echo "launchd_job=1" || echo "launchd_job=0"',
        ]
    )
    out = _run_target_sh(target, script, serial=serial)
    state: Dict[str, object] = {"target": target}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            state[k.strip()] = v.strip() == "1"
    state["opt_in_active"] = bool(state.get("app_flag") or state.get("guest_flag"))
    return state


def enable_bridge(target: str, mock: bool = False, serial: Optional[str] = None) -> Dict[str, object]:
    p = _paths(target)
    lines = []
    if mock:
        lines.append(f'mkdir -p "$(dirname "{p["mock_flag"]}")" && touch "{p["mock_flag"]}"')
    else:
        lines.append(f'mkdir -p "$(dirname "{p["app_flag"]}")" && touch "{p["app_flag"]}"')
        lines.append(f'mkdir -p "$(dirname "{p["guest_flag"]}")" && touch "{p["guest_flag"]}"')
    _run_target_sh(target, "\n".join(lines), serial=serial)
    return query_status(target, serial=serial)


def disable_bridge(target: str, serial: Optional[str] = None) -> Dict[str, object]:
    p = _paths(target)
    script = "\n".join(
        [
            f'rm -f "{p["app_flag"]}" "{p["mock_flag"]}" "{p["guest_flag"]}"',
        ]
    )
    _run_target_sh(target, script, serial=serial)
    return query_status(target, serial=serial)


def summarize_android_xml(xml_text: str) -> Dict[str, object]:
    """Parse UIAutomator XML and summarize PanelView / bridged iOS nodes."""
    root = ET.fromstring(xml_text)
    total = 0
    idroid_nodes = 0
    bridged_ios_nodes = 0
    clickable = 0
    samples: List[Dict[str, str]] = []

    for node in root.iter("node"):
        total += 1
        pkg = node.attrib.get("package", "")
        res_id = node.attrib.get("resource-id", "")
        text = node.attrib.get("text", "")
        desc = node.attrib.get("content-desc", "")
        bounds = node.attrib.get("bounds", "")
        is_click = node.attrib.get("clickable", "false") == "true"

        if pkg.startswith("dev.idroid.panel"):
            idroid_nodes += 1
        # Bridged virtual nodes carry `dev.idroid.panel*:id/<sanitized_bundle_id>_...`
        is_bridged = ":id/" in res_id and (
            "_apple_" in res_id or "_idroid_" in res_id or res_id.split(":id/", 1)[1].startswith("com_")
        )
        if is_bridged:
            bridged_ios_nodes += 1
            if is_click:
                clickable += 1
            if len(samples) < 12 and (text or desc):
                samples.append(
                    {
                        "resource_id": res_id,
                        "class": node.attrib.get("class", ""),
                        "label": text or desc,
                        "bounds": bounds,
                        "clickable": "true" if is_click else "false",
                    }
                )

    return {
        "total_nodes": total,
        "idroid_nodes": idroid_nodes,
        "bridged_ios_nodes": bridged_ios_nodes,
        "bridged_clickable": clickable,
        "samples": samples,
    }


def dump_android_hierarchy(
    serial: Optional[str] = None, out_path: Optional[Path] = None
) -> Tuple[str, Dict[str, object]]:
    remote = "/data/local/tmp/idroid_ax_dump.xml"
    _run_adb(["shell", "uiautomator", "dump", remote], serial=serial, timeout=30)
    xml_bytes = _run_adb(["shell", "cat", remote], serial=serial, timeout=30).stdout
    _run_adb(["shell", "rm", "-f", remote], serial=serial, timeout=15, check=False)
    xml_text = xml_bytes.decode("utf-8", errors="replace")
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(xml_text, encoding="utf-8")
    return xml_text, summarize_android_xml(xml_text)


def launch_panel(ax_bridge: bool = False, serial: Optional[str] = None) -> None:
    cmd = ["shell", "am", "start", "-n", "dev.idroid.panel/.MainActivity"]
    if ax_bridge:
        cmd.extend(["--ez", "ax_bridge", "true"])
    _run_adb(cmd, serial=serial, timeout=20)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Manage iDroid opt-in iOS accessibility bridge state over adb"
    )
    p.add_argument(
        "--target",
        choices=("app", "shell"),
        default=os.environ.get("IDROID_TARGET", "app"),
        help="iDroid runtime target (default: app)",
    )
    p.add_argument("--serial", help="Android device serial (default: ANDROID_SERIAL)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show opt-in flag, daemon binary, launchd job, and socket state")

    p_en = sub.add_parser("enable", help="Enable opt-in AX bridge flags on device")
    p_en.add_argument("--mock", action="store_true", help="Enable Phase 0 offline mock instead of live bridge")

    sub.add_parser("disable", help="Remove opt-in AX bridge flags to restore default zero-overhead mode")

    p_dump = sub.add_parser("dump-android", help="Run uiautomator dump and summarize bridged iOS nodes")
    p_dump.add_argument("--out", type=Path, help="Save raw XML to this file")

    p_launch = sub.add_parser("launch", help="Bring dev.idroid.panel to foreground")
    p_launch.add_argument("--ax-bridge", action="store_true", help="Pass --ez ax_bridge true intent extra")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.cmd == "status":
        print(json.dumps(query_status(args.target, serial=args.serial), indent=2))
        return 0
    if args.cmd == "enable":
        st = enable_bridge(args.target, mock=args.mock, serial=args.serial)
        print(json.dumps(st, indent=2))
        if not args.mock and not st.get("guest_bin"):
            print(
                "note: /usr/libexec/idroid-axbridge is not installed yet; build & install it "
                "with scripts/build-axbridge.sh && scripts/install-axbridge.sh (or bundle it in the APK).",
                file=sys.stderr,
            )
        return 0
    if args.cmd == "disable":
        st = disable_bridge(args.target, serial=args.serial)
        print(json.dumps(st, indent=2))
        return 0
    if args.cmd == "dump-android":
        _, summary = dump_android_hierarchy(serial=args.serial, out_path=args.out)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "launch":
        launch_panel(ax_bridge=args.ax_bridge, serial=args.serial)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
