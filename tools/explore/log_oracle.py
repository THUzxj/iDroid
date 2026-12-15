#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Host-side log oracle and evidence archiver for automated iOS GUI testing on iDroid.

Parses ikernel.log (matching scripts/triage-log.sh fault categories) and gpu-host.log
(pipeline refusals, IOSurface allocation failures, Vulkan device lost / validation
errors), deduplicates findings by normalized signature, diffs against an optional
pre-run byte-offset baseline, and archives per-finding evidence under an output dir.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


# --- Normalization helpers ---------------------------------------------------

_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PID_RE = re.compile(r"\bpid\s+\d+\b", re.IGNORECASE)
_HOST_RE = re.compile(r"\bhost\s+\d+\b", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def normalize_signature_text(text: str) -> str:
    """Strip ephemeral PIDs, UUIDs, and ASLR addresses so identical crashes group together."""
    s = _UUID_RE.sub("UUID", text.strip())
    s = _HEX_RE.sub("0xADDR", s)
    s = _PID_RE.sub("pid N", s)
    s = _HOST_RE.sub("host N", s)
    s = _WS_RE.sub(" ", s)
    return s[:160]


def safe_filename(sig: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", sig).strip("_")
    return s[:96] or "finding"


# --- Regex patterns matching scripts/triage-log.sh + gpu-host ----------------

IKERNEL_PATTERNS: List[Tuple[str, str, re.Pattern[str]]] = [
    (
        "guest_crash",
        "fatal",
        re.compile(
            r"^ikernel: guest (fault|breakpoint \(brk\)|illegal instruction) "
            r"\((?P<prog>.+?) pid (?P<pid>\d+)\): (?P<sig>signal \d+) "
            r"code -?\d+ pc (?P<pc>0x[0-9a-fA-F]+|0)"
        ),
    ),
    (
        "abort_with_payload",
        "fatal",
        re.compile(
            r"^ikernel: abort_with_payload \(pid (?P<pid>\d+) (?P<prog>.+?)\) "
            r"(?P<reason>namespace \d+ code [^:]+: .*)$"
        ),
    ),
    (
        "host_signal",
        "error",
        re.compile(
            r"^ikernel: pid (?P<pid>\d+) \((?P<prog>.+?), host \d+\) "
            r"ended without notice: (?P<sig>host signal \d+)$"
        ),
    ),
    (
        "os_fault",
        "warning",
        re.compile(r"^ikernel: os_fault_with_payload (?P<detail>.+)$"),
    ),
    (
        "jetsam",
        "error",
        re.compile(r"^ikernel: jetsam: pid (?P<pid>\d+) (?P<detail>.+)$"),
    ),
    (
        "reboot",
        "fatal",
        re.compile(r"^ikernel: (?P<detail>reboot\(.+)$"),
    ),
    (
        "cpu_fallback",
        "error",
        re.compile(r"^ikernel: (?P<detail>.*the window server stays on the CPU)$"),
    ),
    (
        "gpu_host_lost",
        "error",
        re.compile(
            r"^ikernel: (?P<detail>"
            r"--gpu .*(?:no host there|the host gave no device|not a socket)"
            r"|the GPU's host at .* is gone"
            r"|no thread for the display's swaps"
            r"|IOSurface .*no surface RAM here"
            r").*$"
        ),
    ),
    (
        "fatal_kernel",
        "fatal",
        re.compile(
            r"^ikernel: (?P<detail>(?:no IOKit registry at|out of memory entries|fatal:).*)$"
        ),
    ),
]

LIBRARY_MSG_RE = re.compile(r"^  (?P<lib>[A-Za-z0-9_.+-]+)'s message: (?P<msg>.+)$")

GPU_PATTERNS: List[Tuple[str, str, re.Pattern[str]]] = [
    (
        "gpu_device_lost",
        "fatal",
        re.compile(
            r"(?P<detail>.*(?:VK_ERROR_DEVICE_LOST|ERROR_DEVICE_LOST|vkQueueSubmit.*failed).*)",
            re.IGNORECASE,
        ),
    ),
    (
        "gpu_pipeline_refused",
        "error",
        re.compile(
            r"(?P<detail>.*(?:pipeline refused|Metal failed to build (?:render |compute )?pipeline|"
            r"failed to (?:build|create) (?:render |compute )?pipeline).*)",
            re.IGNORECASE,
        ),
    ),
    (
        "gpu_iosurface_refused",
        "error",
        re.compile(
            r"(?P<detail>.*(?:IOSurface create refused|IOSurface.*refused).*)",
            re.IGNORECASE,
        ),
    ),
    (
        "gpu_validation_error",
        "warning",
        re.compile(r"(?P<detail>.*(?:VUID-[A-Za-z0-9_-]+|Validation Error:).*)"),
    ),
]


# --- Data structures ---------------------------------------------------------

@dataclasses.dataclass
class Finding:
    signature: str
    kind: str
    severity: str
    source: str
    program: str
    summary: str
    count: int = 1
    first_line: int = 0
    sample_line: str = ""
    sample_pcs: List[str] = dataclasses.field(default_factory=list)
    context: List[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "signature": self.signature,
            "kind": self.kind,
            "severity": self.severity,
            "source": self.source,
            "program": self.program,
            "summary": self.summary,
            "count": self.count,
            "first_line": self.first_line,
            "sample_line": self.sample_line,
            "sample_pcs": self.sample_pcs,
        }


@dataclasses.dataclass
class OracleReport:
    findings: List[Finding]
    library_messages: Dict[str, int]
    ikernel_bytes_scanned: int = 0
    gpu_bytes_scanned: int = 0
    missing_logs: List[str] = dataclasses.field(default_factory=list)

    @property
    def fatal_count(self) -> int:
        return sum(f.count for f in self.findings if f.severity == "fatal")

    @property
    def error_count(self) -> int:
        return sum(f.count for f in self.findings if f.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(f.count for f in self.findings if f.severity == "warning")

    def has_failures(self, fail_on_warning: bool = False) -> bool:
        if self.missing_logs or self.fatal_count > 0 or self.error_count > 0:
            return True
        return fail_on_warning and self.warning_count > 0

    def to_dict(self) -> Dict[str, object]:
        return {
            "totals": {
                "unique_signatures": len(self.findings),
                "fatal": self.fatal_count,
                "error": self.error_count,
                "warning": self.warning_count,
                "ikernel_bytes_scanned": self.ikernel_bytes_scanned,
                "gpu_bytes_scanned": self.gpu_bytes_scanned,
                "missing_logs": list(self.missing_logs),
            },
            "findings": [f.to_dict() for f in self.findings],
            "library_messages": dict(
                sorted(self.library_messages.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
            ),
        }


# --- Log scanning ------------------------------------------------------------

def _slice_context(lines: Sequence[str], index: int, radius: int = 8) -> List[str]:
    lo = max(0, index - radius)
    hi = min(len(lines), index + radius + 1)
    return [f"{i + 1}: {lines[i]}" for i in range(lo, hi)]


def _record_finding(
    bucket: Dict[str, Finding],
    signature: str,
    kind: str,
    severity: str,
    source: str,
    program: str,
    summary: str,
    line_no: int,
    raw_line: str,
    lines: Sequence[str],
    line_idx: int,
    pc: Optional[str] = None,
) -> None:
    existing = bucket.get(signature)
    if existing is None:
        bucket[signature] = Finding(
            signature=signature,
            kind=kind,
            severity=severity,
            source=source,
            program=program,
            summary=summary,
            count=1,
            first_line=line_no,
            sample_line=raw_line,
            sample_pcs=[pc] if pc else [],
            context=_slice_context(lines, line_idx),
        )
    else:
        existing.count += 1
        if pc and pc not in existing.sample_pcs and len(existing.sample_pcs) < 8:
            existing.sample_pcs.append(pc)


def parse_ikernel_lines(
    lines: Sequence[str],
    bucket: Dict[str, Finding],
    lib_msgs: Dict[str, int],
    line_offset: int = 0,
) -> None:
    for idx, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if not line:
            continue
        m_lib = LIBRARY_MSG_RE.match(line)
        if m_lib:
            key = f"{m_lib.group('lib')}: {normalize_signature_text(m_lib.group('msg'))}"
            lib_msgs[key] = lib_msgs.get(key, 0) + 1
            continue

        matched = False
        for kind, severity, pat in IKERNEL_PATTERNS:
            m = pat.match(line)
            if not m:
                continue
            matched = True
            gd = m.groupdict()
            prog = gd.get("prog", "ikernel").strip()
            pc = gd.get("pc")
            if kind == "guest_crash":
                sig_str = gd["sig"]
                prog_norm = normalize_signature_text(prog)
                summary = f"{prog_norm} {sig_str}"
                signature = f"guest_crash:{prog_norm}:{sig_str}"
            elif kind == "abort_with_payload":
                reason_norm = normalize_signature_text(gd["reason"])
                prog_norm = normalize_signature_text(prog)
                # Key on namespace + code prefix for stable deduplication.
                code_part = reason_norm.split(":", 1)[0]
                summary = f"{prog_norm} {reason_norm}"
                signature = f"abort:{prog_norm}:{code_part}"
            elif kind == "host_signal":
                sig_str = gd["sig"]
                prog_norm = normalize_signature_text(prog)
                summary = f"{prog_norm} {sig_str}"
                signature = f"host_signal:{prog_norm}:{sig_str}"
            else:
                detail = normalize_signature_text(gd.get("detail", line))
                summary = detail
                signature = f"{kind}:{detail}"
            _record_finding(
                bucket,
                signature=signature,
                kind=kind,
                severity=severity,
                source="ikernel",
                program=prog,
                summary=summary,
                line_no=line_offset + idx + 1,
                raw_line=line,
                lines=lines,
                line_idx=idx,
                pc=pc,
            )
            break

        # Some setups merge gpu-host stderr into ikernel.log; scan GPU patterns too.
        if not matched:
            _scan_gpu_line(line, idx, line_offset, lines, bucket, source="ikernel")


def _scan_gpu_line(
    line: str,
    idx: int,
    line_offset: int,
    lines: Sequence[str],
    bucket: Dict[str, Finding],
    source: str,
) -> None:
    for kind, severity, pat in GPU_PATTERNS:
        m = pat.match(line)
        if not m:
            continue
        detail = normalize_signature_text(m.group("detail"))
        signature = f"{kind}:{detail}"
        _record_finding(
            bucket,
            signature=signature,
            kind=kind,
            severity=severity,
            source=source,
            program="gpu-host",
            summary=detail,
            line_no=line_offset + idx + 1,
            raw_line=line,
            lines=lines,
            line_idx=idx,
        )
        return


def parse_gpu_lines(
    lines: Sequence[str],
    bucket: Dict[str, Finding],
    line_offset: int = 0,
) -> None:
    for idx, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if not line:
            continue
        _scan_gpu_line(line, idx, line_offset, lines, bucket, source="gpu-host")


def read_tail_bytes(path: Path, offset: int) -> Tuple[str, int]:
    """Read UTF-8-ish text starting at byte offset (resets to 0 if log rotated)."""
    if not path.is_file():
        return "", 0
    size = path.stat().st_size
    start = offset if 0 <= offset <= size else 0
    with path.open("rb") as fh:
        fh.seek(start)
        data = fh.read()
    return data.decode("utf-8", errors="replace"), len(data)


def analyze_logs(
    ikernel_text: str = "",
    gpu_text: str = "",
    ikernel_bytes: int = 0,
    gpu_bytes: int = 0,
    missing_logs: Optional[Sequence[str]] = None,
) -> OracleReport:
    bucket: Dict[str, Finding] = {}
    lib_msgs: Dict[str, int] = {}
    if ikernel_text:
        parse_ikernel_lines(ikernel_text.splitlines(), bucket, lib_msgs)
    if gpu_text:
        parse_gpu_lines(gpu_text.splitlines(), bucket)

    sev_rank = {"fatal": 0, "error": 1, "warning": 2}
    ordered = sorted(
        bucket.values(),
        key=lambda f: (sev_rank.get(f.severity, 9), -f.count, f.signature),
    )
    return OracleReport(
        findings=ordered,
        library_messages=lib_msgs,
        ikernel_bytes_scanned=ikernel_bytes or len(ikernel_text.encode("utf-8", errors="ignore")),
        gpu_bytes_scanned=gpu_bytes or len(gpu_text.encode("utf-8", errors="ignore")),
        missing_logs=list(missing_logs or ()),
    )


# --- ADB helpers -------------------------------------------------------------

def adb_base_cmd(serial: Optional[str] = None) -> List[str]:
    adb = os.environ.get("ADB", "adb")
    cmd = [adb]
    effective_serial = serial or os.environ.get("ANDROID_SERIAL")
    if effective_serial:
        cmd.extend(["-s", effective_serial])
    return cmd


def _adb_shell(args: Sequence[str], serial: Optional[str] = None, timeout: int = 30) -> bytes:
    cmd = adb_base_cmd(serial) + ["shell", *args]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"adb shell failed ({res.returncode}): {err}")
    return res.stdout


# Device model -> subdirectory under files/ (matches app/.../Device.java).
DEVICE_HOME_SUBDIRS: Dict[str, str] = {
    "": "",
    "iPhone14,7": "",
    "iPad14,1": "pad",
    "Watch7,1": "watch",
    "MacBookAir10,1": "mac",
}


def resolve_app_home(device_model: Optional[str] = None) -> str:
    """Return app-relative guest home dir ('files' for iPhone, 'files/pad' for iPad, etc.)."""
    key = (device_model or "").strip()
    sub = DEVICE_HOME_SUBDIRS.get(key, "")
    return f"files/{sub}" if sub else "files"


def detect_app_device(serial: Optional[str] = None) -> str:
    """Read files/device from dev.idroid.panel (empty string means default iPhone)."""
    try:
        raw = _adb_shell(
            ["run-as dev.idroid.panel sh -c 'cat files/device 2>/dev/null || true'"],
            serial=serial,
            timeout=15,
        )
        return raw.decode("utf-8", errors="replace").strip()
    except RuntimeError:
        return ""


def _remote_log_paths(target: str, device_model: Optional[str] = None) -> Tuple[str, str]:
    if target == "app":
        home = resolve_app_home(device_model)
        return f"{home}/ikernel.log", f"{home}/gpu-host.log"
    # Shell target follows scripts/boot.sh (boot.log) and scripts/boot-gpu.sh (idroid-gpu/host.log).
    return "/data/local/tmp/idroid/boot.log", "/data/local/tmp/idroid-gpu/host.log"


def adb_file_info(target: str, path: str, serial: Optional[str] = None) -> Tuple[bool, int]:
    """Return (exists, byte_size) for a remote log file."""
    if target == "app":
        shell_cmd = (
            f"run-as dev.idroid.panel sh -c "
            f"'if [ -f \"{path}\" ]; then printf \"1 \"; wc -c < \"{path}\"; else echo \"0 0\"; fi'"
        )
    else:
        shell_cmd = (
            f"if [ -f \"{path}\" ]; then printf '1 '; wc -c < \"{path}\"; else echo '0 0'; fi"
        )
    out = _adb_shell([shell_cmd], serial=serial).decode("utf-8", errors="replace").strip()
    parts = out.split()
    if len(parts) >= 2 and parts[0] == "1":
        try:
            return True, int(parts[1])
        except ValueError:
            return True, 0
    return False, 0


def adb_file_size(target: str, path: str, serial: Optional[str] = None) -> int:
    _, size = adb_file_info(target, path, serial=serial)
    return size


def adb_read_from_offset(
    target: str, path: str, offset: int = 0, serial: Optional[str] = None
) -> Tuple[str, int, bool]:
    exists, size = adb_file_info(target, path, serial=serial)
    if not exists:
        return "", 0, False
    if size <= 0:
        return "", 0, True
    start = offset if 0 <= offset <= size else 0
    if start >= size:
        return "", 0, True
    # tail -c +N is 1-indexed and works in Android toybox.
    byte_pos = start + 1
    if target == "app":
        shell_cmd = f"run-as dev.idroid.panel sh -c 'tail -c +{byte_pos} \"{path}\" 2>/dev/null'"
    else:
        shell_cmd = f"tail -c +{byte_pos} \"{path}\" 2>/dev/null"
    raw = _adb_shell([shell_cmd], serial=serial, timeout=60)
    return raw.decode("utf-8", errors="replace"), len(raw), True


def capture_adb_baseline(
    target: str, serial: Optional[str] = None, device_model: Optional[str] = None
) -> Dict[str, object]:
    model = device_model if device_model is not None else (
        detect_app_device(serial=serial) if target == "app" else ""
    )
    ik_path, gpu_path = _remote_log_paths(target, device_model=model)
    ik_exists, ik_size = adb_file_info(target, ik_path, serial=serial)
    gpu_exists, gpu_size = adb_file_info(target, gpu_path, serial=serial)
    return {
        "target": target,
        "device_model": model,
        "ikernel_path": ik_path,
        "gpu_path": gpu_path,
        "ikernel_exists": ik_exists,
        "gpu_exists": gpu_exists,
        "ikernel_offset": ik_size,
        "gpu_offset": gpu_size,
    }


# --- Reporting & archiving ---------------------------------------------------

def render_markdown(report: OracleReport) -> str:
    lines: List[str] = [
        "# iDroid Log Oracle Report",
        "",
        f"- Scanned bytes: `ikernel.log`={report.ikernel_bytes_scanned}, "
        f"`gpu-host.log`={report.gpu_bytes_scanned}",
        f"- Totals: **{report.fatal_count}** fatal, **{report.error_count}** error, "
        f"**{report.warning_count}** warning ({len(report.findings)} unique signatures)",
        "",
    ]
    if report.missing_logs:
        lines.append(
            "- **Unavailable required logs:** "
            + ", ".join(f"`{p}`" for p in report.missing_logs)
        )
    if not report.findings:
        if report.missing_logs:
            lines.append("Scan incomplete because one or more required log files were not found.")
        else:
            lines.append("No faults, aborts, jetsam kills, or GPU refusals detected.")
    else:
        lines.append("| Severity | Kind | Count | Program | Summary |")
        lines.append("| --- | --- | ---: | --- | --- |")
        for f in report.findings:
            summary_esc = f.summary.replace("|", "\\|")
            lines.append(
                f"| {f.severity} | `{f.kind}` | {f.count} | `{f.program}` | {summary_esc} |"
            )
    if report.library_messages:
        lines.extend(["", "## Library messages", ""])
        for msg, cnt in sorted(
            report.library_messages.items(), key=lambda kv: (-kv[1], kv[0])
        )[:15]:
            lines.append(f"- ({cnt}x) `{msg}`")
    lines.append("")
    return "\n".join(lines)


def write_evidence(report: OracleReport, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")

    findings_dir = out_dir / "findings"
    for f in report.findings:
        fdir = findings_dir / safe_filename(f.signature)
        fdir.mkdir(parents=True, exist_ok=True)
        (fdir / "finding.json").write_text(
            json.dumps(f.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if f.context:
            (fdir / "context.log").write_text("\n".join(f.context) + "\n", encoding="utf-8")


# --- CLI ---------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="iDroid log oracle for ikernel.log and gpu-host.log"
    )
    p.add_argument("--ikernel-log", type=Path, help="Local path to ikernel.log")
    p.add_argument("--gpu-log", type=Path, help="Local path to gpu-host.log")
    p.add_argument(
        "--adb",
        action="store_true",
        help="Read logs directly from connected Android device over adb",
    )
    p.add_argument(
        "--target",
        choices=("app", "shell"),
        default=os.environ.get("IDROID_TARGET", "app"),
        help="iDroid runtime target when using --adb (default: app)",
    )
    p.add_argument("--serial", help="Android device serial (default: ANDROID_SERIAL)")
    p.add_argument(
        "--snapshot-baseline",
        type=Path,
        help="Record current log byte offsets into JSON file and exit",
    )
    p.add_argument(
        "--baseline",
        type=Path,
        help="Read byte offsets from JSON baseline file and scan only newly appended bytes",
    )
    p.add_argument("--out", type=Path, help="Directory to write report.json/md and findings/")
    p.add_argument("--json", action="store_true", help="Print JSON report to stdout")
    p.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Exit with code 2 on warning-level findings as well as fatal/error",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.snapshot_baseline:
        if args.adb:
            offsets = capture_adb_baseline(args.target, serial=args.serial)
        else:
            offsets = {
                "ikernel_offset": (
                    args.ikernel_log.stat().st_size
                    if args.ikernel_log and args.ikernel_log.is_file()
                    else 0
                ),
                "gpu_offset": (
                    args.gpu_log.stat().st_size
                    if args.gpu_log and args.gpu_log.is_file()
                    else 0
                ),
            }
        args.snapshot_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.snapshot_baseline.write_text(json.dumps(offsets, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(offsets))
        return 0

    ik_offset = 0
    gpu_offset = 0
    if args.baseline and args.baseline.is_file():
        data = json.loads(args.baseline.read_text(encoding="utf-8"))
        ik_offset = int(data.get("ikernel_offset", 0))
        gpu_offset = int(data.get("gpu_offset", 0))

    missing_logs: List[str] = []
    if args.adb:
        model = detect_app_device(serial=args.serial) if args.target == "app" else ""
        ik_path, gpu_path = _remote_log_paths(args.target, device_model=model)
        ik_text, ik_bytes, ik_exists = adb_read_from_offset(
            args.target, ik_path, offset=ik_offset, serial=args.serial
        )
        gpu_text, gpu_bytes, _gpu_exists = adb_read_from_offset(
            args.target, gpu_path, offset=gpu_offset, serial=args.serial
        )
        if not ik_exists:
            missing_logs.append(ik_path)
    else:
        if not args.ikernel_log and not args.gpu_log:
            print("error: pass --ikernel-log/--gpu-log or --adb", file=sys.stderr)
            return 1
        if args.ikernel_log and not args.ikernel_log.is_file():
            missing_logs.append(str(args.ikernel_log))
        if args.gpu_log and not args.gpu_log.is_file():
            missing_logs.append(str(args.gpu_log))
        ik_text, ik_bytes = (
            read_tail_bytes(args.ikernel_log, ik_offset) if args.ikernel_log else ("", 0)
        )
        gpu_text, gpu_bytes = (
            read_tail_bytes(args.gpu_log, gpu_offset) if args.gpu_log else ("", 0)
        )

    report = analyze_logs(
        ikernel_text=ik_text,
        gpu_text=gpu_text,
        ikernel_bytes=ik_bytes,
        gpu_bytes=gpu_bytes,
        missing_logs=missing_logs,
    )

    if args.out:
        write_evidence(report, args.out)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(render_markdown(report))

    return 2 if report.has_failures(fail_on_warning=args.fail_on_warning) else 0


if __name__ == "__main__":
    raise SystemExit(main())
