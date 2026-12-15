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

from log_oracle import adb_base_cmd, detect_app_device, resolve_app_home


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


def _paths(target: str, device_model: Optional[str] = None) -> Dict[str, str]:
    if target == "app":
        home = resolve_app_home(device_model)
        return {
            "home": home,
            "app_flag": "files/ax-bridge",
            "mock_flag": "files/ax-bridge-mock",
            "guest_flag": f"{home}/root/private/var/idroid/ax-bridge-enabled",
            "guest_bin": f"{home}/root/usr/libexec/idroid-axbridge",
            "guest_sock": f"{home}/root/private/var/idroid/ax.sock",
            "launchd_plist": f"{home}/root/System/Library/xpc/launchd.plist",
        }
    return {
        "home": "/data/local/tmp/idroid",
        "app_flag": "/data/local/tmp/idroid/ax-bridge",
        "mock_flag": "/data/local/tmp/idroid/ax-bridge-mock",
        "guest_flag": "/data/local/tmp/idroid/root/private/var/idroid/ax-bridge-enabled",
        "guest_bin": "/data/local/tmp/idroid/root/usr/libexec/idroid-axbridge",
        "guest_sock": "/data/local/tmp/idroid/root/private/var/idroid/ax.sock",
        "launchd_plist": "/data/local/tmp/idroid/root/System/Library/xpc/launchd.plist",
    }


def _resolve_model(target: str, serial: Optional[str], device_model: Optional[str]) -> str:
    if target != "app":
        return ""
    if device_model is not None:
        return device_model
    return detect_app_device(serial=serial)


def query_status(
    target: str, serial: Optional[str] = None, device_model: Optional[str] = None
) -> Dict[str, object]:
    model = _resolve_model(target, serial, device_model)
    p = _paths(target, device_model=model)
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
    state: Dict[str, object] = {
        "target": target,
        "device_model": model or ("iPhone14,7" if target == "app" else "shell"),
        "home": p["home"],
    }
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            state[k.strip()] = v.strip() == "1"
    # For app target, files/ax-bridge is the single authoritative live opt-in flag;
    # for shell target (no app), guest_flag is authoritative.
    if target == "app":
        state["opt_in_active"] = bool(state.get("app_flag"))
    else:
        state["opt_in_active"] = bool(state.get("guest_flag"))
    return state


def enable_bridge(
    target: str,
    mock: bool = False,
    serial: Optional[str] = None,
    device_model: Optional[str] = None,
) -> Dict[str, object]:
    model = _resolve_model(target, serial, device_model)
    p = _paths(target, device_model=model)
    lines: List[str] = []
    if mock:
        # Live and mock modes are mutually exclusive: clear live & guest flags when enabling mock.
        rm_targets = [p["app_flag"], p["guest_flag"]]
        if target == "app":
            for extra_home in ("files", "files/pad", "files/watch"):
                rm_targets.append(f"{extra_home}/root/private/var/idroid/ax-bridge-enabled")
        quoted = " ".join(f'"{t}"' for t in dict.fromkeys(rm_targets))
        lines.append(f"rm -f {quoted}")
        lines.append(f'mkdir -p "$(dirname "{p["mock_flag"]}")" && touch "{p["mock_flag"]}"')
    else:
        lines.append(f'rm -f "{p["mock_flag"]}"')
        lines.append(f'mkdir -p "$(dirname "{p["app_flag"]}")" && touch "{p["app_flag"]}"')
        lines.append(f'mkdir -p "$(dirname "{p["guest_flag"]}")" && touch "{p["guest_flag"]}"')
    _run_target_sh(target, "\n".join(lines), serial=serial)
    return query_status(target, serial=serial, device_model=model)


def disable_bridge(
    target: str,
    serial: Optional[str] = None,
    device_model: Optional[str] = None,
    include_mock: bool = True,
) -> Dict[str, object]:
    model = _resolve_model(target, serial, device_model)
    p = _paths(target, device_model=model)
    rm_targets = [p["app_flag"], p["guest_flag"]]
    if include_mock:
        rm_targets.append(p["mock_flag"])
    if target == "app":
        # Clean guest flags across all iOS device profiles so switching between Phone and iPad
        # never leaves another profile opted in after disable.
        for extra_home in ("files", "files/pad", "files/watch"):
            rm_targets.append(f"{extra_home}/root/private/var/idroid/ax-bridge-enabled")
    quoted = " ".join(f'"{t}"' for t in dict.fromkeys(rm_targets))
    _run_target_sh(target, f"rm -f {quoted}", serial=serial)
    return query_status(target, serial=serial, device_model=model)


def restore_flags(
    target: str,
    prior_state: Dict[str, object],
    serial: Optional[str] = None,
    device_model: Optional[str] = None,
) -> Dict[str, object]:
    """Restore each opt-in flag independently to its exact pre-run boolean value."""
    model = _resolve_model(target, serial, device_model)
    p = _paths(target, device_model=model)
    cmds: List[str] = []
    for key in ("app_flag", "mock_flag", "guest_flag"):
        if key not in prior_state:
            continue
        path = p[key]
        if prior_state[key]:
            cmds.append(f'mkdir -p "$(dirname "{path}")" && touch "{path}"')
        else:
            cmds.append(f'rm -f "{path}"')
    if cmds:
        _run_target_sh(target, "\n".join(cmds), serial=serial)
    return query_status(target, serial=serial, device_model=model)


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
        # AxSnapshot.Node.viewIdResourceName() formats every bridged virtual node as
        # `<android_package>:id/<sanitized_bundle_id>__<node_part>` regardless of bundle domain
        # prefix (com.*, org.*, net.*, io.*, etc.).
        id_prefix = f"{pkg}:id/"
        is_bridged = False
        if pkg.startswith("dev.idroid.panel") and res_id.startswith(id_prefix):
            entry = res_id[len(id_prefix):]
            if "__" in entry:
                bundle_part, node_part = entry.split("__", 1)
                is_bridged = bool(bundle_part and node_part)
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


def launch_panel(serial: Optional[str] = None) -> None:
    cmd = ["shell", "am", "start", "-n", "dev.idroid.panel/.MainActivity"]
    _run_adb(cmd, serial=serial, timeout=20)


def restart_panel(serial: Optional[str] = None) -> None:
    _run_adb(["shell", "am", "force-stop", "dev.idroid.panel"], serial=serial, timeout=20)
    launch_panel(serial=serial)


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

    sub.add_parser("launch", help="Bring dev.idroid.panel to foreground")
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
                f"note: /usr/libexec/idroid-axbridge is not installed yet; build & install it with "
                f"scripts/build-axbridge.sh && IDROID_TARGET={args.target} scripts/install-axbridge.sh "
                "(or bundle it in the APK).",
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
        launch_panel(serial=args.serial)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
