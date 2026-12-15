# iDroid Automated UI Exploration & Log Oracle (`tools/explore/`)

Developer-only test harness for driving iOS apps running inside `dev.idroid.panel` with
mainstream Android UI testing tools (**Fastbot**, **Kea2**, **Maestro**, `uiautomator2`)
and catching iOS/GPU regressions via `ikernel.log` + `gpu-host.log`.

> **Default-off guarantee:** Regular non-developer users never enable the accessibility
> bridge and incur zero runtime, memory, or boot overhead.

## Quick start

1. **Build & install the optional guest bridge daemon** (once per firmware/root; pass
   `IDROID_TARGET=app` so the binary lands in the active app guest root — `files/root` for
   iPhone or `files/pad/root` when `files/device` selects `iPad14,1` — matching `bridge_ctl.py`):

   ```sh
   scripts/build-axbridge.sh
   IDROID_TARGET=app scripts/install-axbridge.sh  # or bundle into APK via scripts/build-apk.sh
   ```

   > **Shell target note:** `scripts/boot.sh` / `scripts/boot-gpu.sh` (`IDROID_TARGET=shell`)
   > runs iOS without the Android panel application. `log_oracle.py --adb --target shell`
   > reads `/data/local/tmp/idroid/boot.log` and `/data/local/tmp/idroid-gpu/host.log`
   > standalone, whereas Android hierarchy checks (`bridge_ctl.py dump-android`) and Android
   > UI tools (Fastbot, Kea2, Maestro) require the `app` target with an attached Android
   > `PanelAccessibilityProvider`.

2. **Opt in on the device** (creates the authoritative `files/ax-bridge` flag and active profile's `ax-bridge-enabled`):

   ```sh
   python3 tools/explore/bridge_ctl.py enable
   python3 tools/explore/bridge_ctl.py status
   ```

   Restart iOS once (or pass `--enable-bridge --restart-guest` to `run_explore.py`) so
   `GuestFiles` / `fwprep job` registers `dev.idroid.axbridge` in `launchd.plist`.

3. **Verify the bridged Android accessibility tree**:

   ```sh
   python3 tools/explore/bridge_ctl.py dump-android
   ```

4. **Run a UI test tool with automatic baseline diffing + log oracle**:

   ```sh
   # Maestro semantic regression flow
   python3 tools/explore/run_explore.py --tool maestro \
     --flow tools/explore/configs/maestro-ios-smoke.yaml

   # Fastbot exploration (pushes configs/fastbot-max.widget.black + configs/fastbot-max.config
   # so destructive iOS controls are blocked and random edge-swipe / AppSwitch fuzzing is off)
   python3 tools/explore/run_explore.py --tool fastbot \
     --minutes 10 --push-fastbot-blacklist

   # Kea2 property-based exploration
   python3 tools/explore/run_explore.py --tool kea2 \
     --property-file tools/explore/configs/kea2_ios_properties.py --minutes 10

   # Any custom script / uiautomator2 command
   python3 tools/explore/run_explore.py --tool custom --cmd "python3 my_test.py"
   ```

   Artifacts (`report.json`, `report.md`, `findings/<sig>/context.log`, `post-run.png`,
   `post-run-ui.xml`) are written under git-ignored `work/explore/<timestamp>-<tool>/`.

5. **Run the log oracle standalone** (against local files or live over `adb`):

   ```sh
   python3 tools/explore/log_oracle.py --adb --target app --out work/explore/triage
   python3 tools/explore/log_oracle.py --ikernel-log ikernel.log --gpu-log gpu-host.log
   ```

6. **Restore default zero-overhead mode** when finished testing:

   ```sh
   python3 tools/explore/bridge_ctl.py disable
   ```
