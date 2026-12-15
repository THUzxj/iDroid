# SPDX-License-Identifier: GPL-3.0-or-later
"""
Sample Kea2 property-based test template for iOS apps running inside iDroid.

This template demonstrates combining:
  1. Bridged iOS accessibility nodes (exposed under dev.idroid.panel with
     `<sanitized_bundle_id>_*` resource IDs when opt-in ax-bridge mode is active).
  2. iDroid's host-side log oracle (tools/explore/log_oracle.py) to assert that
     no guest crash, abort_with_payload, jetsam kill, or GPU pipeline/IOSurface
     refusal occurs during state transitions.

Usage (requires kea2 installed in your test environment):
  python3 tools/explore/run_explore.py --tool kea2 \
    --property-file tools/explore/configs/kea2_ios_properties.py --minutes 10
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Allow importing log_oracle from tools/explore/ when launched by kea2.
_EXPLORE_DIR = Path(__file__).resolve().parent.parent
if str(_EXPLORE_DIR) not in sys.path:
    sys.path.insert(0, str(_EXPLORE_DIR))

from log_oracle import (  # noqa: E402
    _remote_log_paths,
    adb_read_from_offset,
    analyze_logs,
    capture_adb_baseline,
)

try:
    from kea2 import Options, precondition, prob, rule
except ImportError:  # pragma: no cover - template stays importable without kea2
    Options = None

    def precondition(_fn):
        return lambda fn: fn

    def prob(_p):
        return lambda fn: fn

    def rule():
        return lambda fn: fn


class IDroidPhotosProperties:
    """Example Kea2 properties exercising bridged iOS Photos and Settings UIs."""

    def __init__(self, driver) -> None:
        self.d = driver
        self.target = os.environ.get("IDROID_TARGET", "app")
        self.serial = os.environ.get("ANDROID_SERIAL")
        self._baseline = capture_adb_baseline(self.target, serial=self.serial)

    def _assert_no_new_faults(self) -> None:
        model = str(self._baseline.get("device_model", "")) if self.target == "app" else ""
        ik_path, gpu_path = _remote_log_paths(self.target, device_model=model)
        ik_text, ik_bytes, ik_exists = adb_read_from_offset(
            self.target,
            ik_path,
            offset=int(self._baseline.get("ikernel_offset", 0)),
            serial=self.serial,
        )
        gpu_text, gpu_bytes, _gpu_exists = adb_read_from_offset(
            self.target,
            gpu_path,
            offset=int(self._baseline.get("gpu_offset", 0)),
            serial=self.serial,
        )
        missing = [] if ik_exists else [ik_path]
        report = analyze_logs(ik_text, gpu_text, ik_bytes, gpu_bytes, missing_logs=missing)
        assert not report.has_failures(), (
            f"iDroid log oracle detected {report.fatal_count} fatal / "
            f"{report.error_count} error / {len(report.missing_logs)} missing-log findings: "
            + "; ".join(f"{f.kind}:{f.summary}" for f in report.findings[:5])
        )
        # Advance baseline after passing check so each step checks incremental faults.
        self._baseline = capture_adb_baseline(self.target, serial=self.serial)

    @precondition(
        lambda self: self.d(
            resourceIdMatches=r".*com_apple_mobileslideshow.*"
        ).exists
    )
    @prob(0.5)
    @rule()
    def photos_controls_stay_fault_free(self) -> None:
        """Tapping visible non-destructive Photos controls must not crash or refuse GPU pipelines."""
        edit_btn = self.d(textMatches=r"(?i)^(Edit|编辑)$")
        if edit_btn.exists:
            edit_btn.click()
            self.d.sleep(1.0)
        self._assert_no_new_faults()

    @precondition(
        lambda self: self.d(
            resourceIdMatches=r".*com_apple_Preferences.*"
        ).exists
    )
    @prob(0.5)
    @rule()
    def settings_navigation_stays_fault_free(self) -> None:
        """Navigating Settings sub-pages must remain responsive and fault-free."""
        general = self.d(textMatches=r"(?i)^(General|通用|Wi-Fi|无线局域网)$")
        if general.exists:
            general.click()
            self.d.sleep(0.8)
        self._assert_no_new_faults()
