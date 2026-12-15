#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for tools/explore/{log_oracle,bridge_ctl,run_explore} and configs."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

EXPLORE_DIR = Path(__file__).resolve().parent
if str(EXPLORE_DIR) not in sys.path:
    sys.path.insert(0, str(EXPLORE_DIR))

import bridge_ctl  # noqa: E402
import log_oracle  # noqa: E402
import run_explore  # noqa: E402


SAMPLE_IKERNEL_LOG = """\
ikernel: boot start
ikernel: guest fault (MobileSlideShow pid 412): signal 11 code 1 pc 0x18a012340 addr 0x0
  CoreFoundation's message: *** Terminating app due to uncaught exception
ikernel: guest fault (MobileSlideShow pid 518): signal 11 code 1 pc 0x19f056780 addr 0x0
ikernel: abort_with_payload (pid 601 backboardd) namespace 5 code 0x101: Metal pipeline failed at 0x100400
ikernel: pid 700 (SpringBoard, host 12345) ended without notice: host signal 9
ikernel: os_fault_with_payload pid 601 backboardd minor glitch
ikernel: jetsam: pid 810 (com.apple.mobilesafari) killed for memory
ikernel: warning: the window server stays on the CPU
ikernel: the GPU's host at @idroid.gpu is gone
"""

SAMPLE_GPU_LOG = """\
gpu-host: ready
gpu-host: pipeline refused: fragment attachment feedback loop unsupported (0xdeadbeef)
gpu-host: pipeline refused: fragment attachment feedback loop unsupported (0x12345678)
gpu-host: IOSurface create refused: unsupported pixel format 0x42475241
gpu-host: vkQueueSubmit failed: VK_ERROR_DEVICE_LOST
gpu-host: Validation Error: [ VUID-VkRenderPass-00123 ] layout mismatch
"""


class LogOracleTests(unittest.TestCase):
    def test_analyze_deduplicates_aslr_and_classifies_all_categories(self) -> None:
        report = log_oracle.analyze_logs(SAMPLE_IKERNEL_LOG, SAMPLE_GPU_LOG)
        by_sig = {f.signature: f for f in report.findings}

        # Two MobileSlideShow SIGSEGV crashes at different ASLR PCs collapse into 1 signature.
        crash = by_sig["guest_crash:MobileSlideShow:signal 11"]
        self.assertEqual(crash.severity, "fatal")
        self.assertEqual(crash.count, 2)
        self.assertEqual(crash.sample_pcs, ["0x18a012340", "0x19f056780"])

        # Abort with payload, host SIGKILL, jetsam, CPU fallback, GPU host lost, os_fault.
        self.assertIn("abort:backboardd:namespace 5 code 0xADDR", by_sig)
        self.assertIn("host_signal:SpringBoard:host signal 9", by_sig)
        self.assertTrue(any(f.kind == "jetsam" for f in report.findings))
        self.assertTrue(any(f.kind == "cpu_fallback" for f in report.findings))
        self.assertTrue(any(f.kind == "gpu_host_lost" for f in report.findings))
        self.assertTrue(any(f.kind == "os_fault" for f in report.findings))

        # GPU findings: two pipeline refusals differing only in hex address collapse into 1.
        pipe = [f for f in report.findings if f.kind == "gpu_pipeline_refused"]
        self.assertEqual(len(pipe), 1)
        self.assertEqual(pipe[0].count, 2)
        self.assertTrue(any(f.kind == "gpu_iosurface_refused" for f in report.findings))
        self.assertTrue(any(f.kind == "gpu_device_lost" and f.severity == "fatal" for f in report.findings))
        self.assertTrue(any(f.kind == "gpu_validation_error" and f.severity == "warning" for f in report.findings))

        # Library messages captured.
        self.assertEqual(len(report.library_messages), 1)
        self.assertTrue(report.has_failures())

    def test_clean_logs_pass(self) -> None:
        report = log_oracle.analyze_logs("ikernel: boot ok\n", "gpu-host: initialized\n")
        self.assertFalse(report.has_failures())
        self.assertEqual(report.fatal_count, 0)
        self.assertEqual(report.error_count, 0)
        self.assertEqual(report.warning_count, 0)

    def test_uuid_container_paths_deduplicate(self) -> None:
        log = (
            "ikernel: pid 10 (/private/var/containers/Bundle/Application/"
            "11111111-2222-3333-4444-555555555555/Demo.app/Demo, host 1) "
            "ended without notice: host signal 9\n"
            "ikernel: pid 20 (/private/var/containers/Bundle/Application/"
            "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE/Demo.app/Demo, host 2) "
            "ended without notice: host signal 9\n"
        )
        report = log_oracle.analyze_logs(log)
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.findings[0].count, 2)
        self.assertIn("UUID", report.findings[0].signature)

    def test_baseline_diff_and_rotation_and_evidence_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ik = root / "ikernel.log"
            gpu = root / "gpu-host.log"
            baseline = root / "baseline.json"
            out_dir = root / "out"

            # Pre-existing crash before run starts.
            ik.write_text(
                "ikernel: guest fault (oldapp pid 1): signal 11 code 1 pc 0x100\n",
                encoding="utf-8",
            )
            gpu.write_text("gpu-host: started\n", encoding="utf-8")

            rc = log_oracle.main(
                [
                    "--ikernel-log",
                    str(ik),
                    "--gpu-log",
                    str(gpu),
                    "--snapshot-baseline",
                    str(baseline),
                ]
            )
            self.assertEqual(rc, 0)

            # No new faults appended -> exit 0.
            rc = log_oracle.main(
                [
                    "--ikernel-log",
                    str(ik),
                    "--gpu-log",
                    str(gpu),
                    "--baseline",
                    str(baseline),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)

            # Append a new GPU pipeline refusal -> exit 2 and archive evidence.
            with gpu.open("a", encoding="utf-8") as fh:
                fh.write("gpu-host: Metal failed to build render pipeline: bad format\n")

            rc = log_oracle.main(
                [
                    "--ikernel-log",
                    str(ik),
                    "--gpu-log",
                    str(gpu),
                    "--baseline",
                    str(baseline),
                    "--out",
                    str(out_dir),
                    "--json",
                ]
            )
            self.assertEqual(rc, 2)
            saved = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["totals"]["error"], 1)
            self.assertEqual(saved["totals"]["fatal"], 0)
            self.assertTrue((out_dir / "report.md").is_file())
            finding_dirs = list((out_dir / "findings").iterdir())
            self.assertEqual(len(finding_dirs), 1)
            self.assertTrue((finding_dirs[0] / "context.log").is_file())

            # Simulate log rotation (file becomes shorter than baseline offset).
            ik.write_text("ikernel: reboot(0x1)\n", encoding="utf-8")
            text, _ = log_oracle.read_tail_bytes(ik, offset=99999)
            self.assertIn("reboot(0x1)", text)


class BridgeCtlAndConfigsTests(unittest.TestCase):
    def test_summarize_android_xml_counts_bridged_ios_nodes(self) -> None:
        xml = """\
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node package="dev.idroid.panel" class="android.view.View" resource-id="" text="" content-desc="iOS display" clickable="false" bounds="[0,0][1440,3200]">
    <node package="dev.idroid.panel" class="android.widget.Button" resource-id="dev.idroid.panel:id/com_apple_Preferences_wifi" text="Wi-Fi" content-desc="Wi-Fi" clickable="true" bounds="[40,400][1400,560]" />
    <node package="dev.idroid.panel" class="android.widget.TextView" resource-id="dev.idroid.panel:id/com_apple_Preferences_title" text="Settings" content-desc="Settings" clickable="false" bounds="[40,180][600,280]" />
  </node>
</hierarchy>
"""
        summary = bridge_ctl.summarize_android_xml(xml)
        self.assertEqual(summary["total_nodes"], 3)
        self.assertEqual(summary["idroid_nodes"], 3)
        self.assertEqual(summary["bridged_ios_nodes"], 2)
        self.assertEqual(summary["bridged_clickable"], 1)
        self.assertEqual(len(summary["samples"]), 2)

    def test_fastbot_blacklist_valid_json(self) -> None:
        bl_path = EXPLORE_DIR / "configs" / "fastbot-max.widget.black"
        rules = json.loads(bl_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(rules), 8)
        xpaths = " ".join(r["xpath"] for r in rules)
        self.assertIn("Erase All Content and Settings", xpaths)
        self.assertIn("抹掉所有内容和设置", xpaths)

        cfg_path = EXPLORE_DIR / "configs" / "fastbot-max.config"
        cfg_text = cfg_path.read_text(encoding="utf-8")
        self.assertIn("max.fuzzingRate = 0.0D", cfg_text)
        self.assertIn("max.doAppSwitchFuzzing = 0.0", cfg_text)

    def test_run_explore_builds_commands(self) -> None:
        ns = argparse.Namespace(
            serial="e3a1adee",
            minutes=3,
            throttle_ms=400,
            flow=None,
            property_file=None,
            cmd="echo ok",
        )
        out = Path("/tmp/out")
        fb = run_explore.build_tool_command("fastbot", ns, out)
        self.assertIn("e3a1adee", fb)
        self.assertTrue(any("dev.idroid.panel" in tok for tok in fb))

        ms = run_explore.build_tool_command("maestro", ns, out)
        self.assertEqual(ms[:4], ["maestro", "--device", "e3a1adee", "test"])

        k2 = run_explore.build_tool_command("kea2", ns, out)
        self.assertEqual(k2[:2], ["kea2", "run"])
        self.assertIn("180", k2)

        cu = run_explore.build_tool_command("custom", ns, out)
        self.assertEqual(cu, ["echo", "ok"])

    def test_kea2_template_importable_without_kea2_installed(self) -> None:
        cfg_dir = EXPLORE_DIR / "configs"
        if str(cfg_dir) not in sys.path:
            sys.path.insert(0, str(cfg_dir))
        import kea2_ios_properties  # noqa: E402

        self.assertTrue(hasattr(kea2_ios_properties, "IDroidPhotosProperties"))


if __name__ == "__main__":
    unittest.main()
