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
from unittest import mock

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

    def test_target_log_paths_for_phone_ipad_and_shell(self) -> None:
        self.assertEqual(
            log_oracle._remote_log_paths("app", ""),
            ("files/ikernel.log", "files/gpu-host.log"),
        )
        self.assertEqual(
            log_oracle._remote_log_paths("app", "iPad14,1"),
            ("files/pad/ikernel.log", "files/pad/gpu-host.log"),
        )
        self.assertEqual(
            log_oracle._remote_log_paths("shell"),
            ("/data/local/tmp/idroid/boot.log", "/data/local/tmp/idroid-gpu/host.log"),
        )

    def test_missing_required_log_fails_oracle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.log"
            rc = log_oracle.main(["--ikernel-log", str(missing), "--json"])
            self.assertEqual(rc, 2)
        rep = log_oracle.analyze_logs("", "", missing_logs=["/data/local/tmp/idroid/boot.log"])
        self.assertTrue(rep.has_failures())
        self.assertIn("Unavailable required logs", log_oracle.render_markdown(rep))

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
    <node package="dev.idroid.panel" class="android.widget.Button" resource-id="dev.idroid.panel:id/com_apple_Preferences__wifi" text="Wi-Fi" content-desc="Wi-Fi" clickable="true" bounds="[40,400][1400,560]" />
    <node package="dev.idroid.panel" class="android.widget.TextView" resource-id="dev.idroid.panel:id/com_apple_Preferences__title" text="Settings" content-desc="Settings" clickable="false" bounds="[40,180][600,280]" />
  </node>
</hierarchy>
"""
        summary = bridge_ctl.summarize_android_xml(xml)
        self.assertEqual(summary["total_nodes"], 3)
        self.assertEqual(summary["idroid_nodes"], 3)
        self.assertEqual(summary["bridged_ios_nodes"], 2)
        self.assertEqual(summary["bridged_clickable"], 1)
        self.assertEqual(len(summary["samples"]), 2)

    def test_readiness_recognizes_third_party_bundles_and_ignores_android_nodes(self) -> None:
        xml_third_party = """\
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node package="dev.idroid.panel" class="android.widget.FrameLayout" resource-id="android:id/content" text="" content-desc="" clickable="false" bounds="[0,0][1440,3200]">
    <node package="dev.idroid.panel" class="android.view.View" resource-id="dev.idroid.panel:id/toolbar_title" text="iDroid" content-desc="" clickable="false" bounds="[0,0][1440,120]" />
    <node package="com.other.app" class="android.widget.Button" resource-id="com.other.app:id/org_other__btn" text="Other" content-desc="" clickable="true" bounds="[0,0][100,100]" />
    <node package="dev.idroid.panel" class="android.widget.Button" resource-id="dev.idroid.panel:id/org_example_reader__Edit" text="Edit" content-desc="Edit" clickable="true" bounds="[40,400][400,520]" />
    <node package="dev.idroid.panel" class="android.widget.Button" resource-id="dev.idroid.panel:id/net_foo_bar__Next_7" text="Next" content-desc="Next" clickable="true" bounds="[40,600][400,720]" />
  </node>
</hierarchy>
"""
        summary = bridge_ctl.summarize_android_xml(xml_third_party)
        self.assertEqual(summary["bridged_ios_nodes"], 2)
        self.assertEqual(summary["bridged_clickable"], 2)

        xml_unbridged = """\
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node package="dev.idroid.panel" class="android.widget.FrameLayout" resource-id="android:id/content" text="" content-desc="" clickable="false" bounds="[0,0][1440,3200]">
    <node package="dev.idroid.panel" class="android.view.View" resource-id="dev.idroid.panel:id/panel_surface" text="" content-desc="" clickable="false" bounds="[0,0][1440,3200]" />
  </node>
</hierarchy>
"""
        st_active = {"guest_bin": True, "launchd_job": True, "guest_sock": True}
        with mock.patch.object(run_explore, "query_status", return_value=st_active), \
             mock.patch.object(
                 run_explore,
                 "dump_android_hierarchy",
                 return_value=(xml_third_party, bridge_ctl.summarize_android_xml(xml_third_party)),
             ):
            ok, reason, _ = run_explore.check_bridge_readiness("app")
            self.assertTrue(ok, reason)

        with mock.patch.object(run_explore, "query_status", return_value=st_active), \
             mock.patch.object(
                 run_explore,
                 "dump_android_hierarchy",
                 return_value=(xml_unbridged, bridge_ctl.summarize_android_xml(xml_unbridged)),
             ):
            ok, _, _ = run_explore.check_bridge_readiness("app")
            self.assertFalse(ok)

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

    def test_ipad_paths_and_cross_profile_disable(self) -> None:
        ipad_paths = bridge_ctl._paths("app", device_model="iPad14,1")
        self.assertEqual(ipad_paths["guest_flag"], "files/pad/root/private/var/idroid/ax-bridge-enabled")
        self.assertEqual(ipad_paths["guest_sock"], "files/pad/root/private/var/idroid/ax.sock")

        seen_scripts = []

        def fake_run_sh(target, script, serial=None, timeout=30, check=True):
            seen_scripts.append(script)
            return "app_flag=0\nmock_flag=0\nguest_flag=0\nguest_bin=0\nguest_sock=0\nlaunchd_job=0\n"

        with mock.patch.object(bridge_ctl, "_run_target_sh", side_effect=fake_run_sh):
            st = bridge_ctl.disable_bridge("app", device_model="iPad14,1")
        self.assertFalse(st["opt_in_active"])
        self.assertIn("files/root/private/var/idroid/ax-bridge-enabled", seen_scripts[0])
        self.assertIn("files/pad/root/private/var/idroid/ax-bridge-enabled", seen_scripts[0])

    def test_enable_live_and_mock_are_mutually_exclusive(self) -> None:
        scripts: list[str] = []

        def fake_run_sh(target, script, serial=None, timeout=30, check=True):
            scripts.append(script)
            return "app_flag=0\nmock_flag=1\nguest_flag=0\nguest_bin=0\nguest_sock=0\nlaunchd_job=0\n"

        with mock.patch.object(bridge_ctl, "_run_target_sh", side_effect=fake_run_sh):
            bridge_ctl.enable_bridge("app", mock=True, device_model="iPad14,1")
        self.assertIn('rm -f "files/ax-bridge"', scripts[0])
        self.assertIn("files/pad/root/private/var/idroid/ax-bridge-enabled", scripts[0])
        self.assertIn('touch "files/ax-bridge-mock"', scripts[0])

        scripts.clear()
        with mock.patch.object(bridge_ctl, "_run_target_sh", side_effect=fake_run_sh):
            bridge_ctl.enable_bridge("app", mock=False, device_model="iPad14,1")
        self.assertIn('rm -f "files/ax-bridge-mock"', scripts[0])
        self.assertIn('touch "files/ax-bridge"', scripts[0])
        self.assertIn('touch "files/pad/root/private/var/idroid/ax-bridge-enabled"', scripts[0])

    def test_run_explore_restores_exact_flags_on_readiness_or_baseline_failure(self) -> None:
        prior = {
            "device_model": "iPad14,1",
            "app_flag": False,
            "mock_flag": True,
            "guest_flag": False,
            "guest_bin": True,
            "guest_sock": False,
            "launchd_job": False,
            "opt_in_active": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "run"
            # Case 1: bridge not ready -> exit 3 AND restore_flags called with prior (mock_flag=True preserved).
            with mock.patch.object(run_explore, "query_status", return_value=prior), \
                 mock.patch.object(run_explore, "enable_bridge") as m_en, \
                 mock.patch.object(run_explore, "restore_flags") as m_restore:
                rc = run_explore.main(
                    ["--tool", "custom", "--cmd", "true", "--enable-bridge", "--out", str(out_dir)]
                )
            self.assertEqual(rc, 3)
            m_en.assert_called_once_with("app", serial=None, device_model="iPad14,1")
            m_restore.assert_called_once_with("app", prior, serial=None, device_model="iPad14,1")

            # Case 2: baseline capture raises -> restore_flags STILL runs in finally.
            with mock.patch.object(run_explore, "query_status", return_value=prior), \
                 mock.patch.object(run_explore, "enable_bridge"), \
                 mock.patch.object(run_explore, "ensure_bridge_ready", return_value=(True, "ok")), \
                 mock.patch.object(run_explore, "capture_adb_baseline", side_effect=RuntimeError("adb lost")), \
                 mock.patch.object(run_explore, "restore_flags") as m_restore:
                with self.assertRaises(RuntimeError):
                    run_explore.main(
                        ["--tool", "custom", "--cmd", "true", "--enable-bridge", "--out", str(out_dir)]
                    )
            m_restore.assert_called_once_with("app", prior, serial=None, device_model="iPad14,1")

            # Case 3: enable_bridge fails partway through writing flags -> cleanup ALREADY armed.
            with mock.patch.object(run_explore, "query_status", return_value=prior), \
                 mock.patch.object(run_explore, "enable_bridge", side_effect=RuntimeError("partial adb drop")), \
                 mock.patch.object(run_explore, "restore_flags") as m_restore:
                with self.assertRaises(RuntimeError):
                    run_explore.main(
                        ["--tool", "custom", "--cmd", "true", "--enable-bridge", "--out", str(out_dir)]
                    )
            m_restore.assert_called_once_with("app", prior, serial=None, device_model="iPad14,1")


if __name__ == "__main__":
    unittest.main()
