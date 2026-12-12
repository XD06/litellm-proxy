#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stop running sse2json.py proxy process(es) safely across Windows and POSIX."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
from typing import Iterable, List, Optional

_SSE2JSON_SCRIPT_RE = re.compile(r"(?<![A-Za-z0-9_])sse2json\.py\b", re.IGNORECASE)
_PYTHON_PROC_RE = re.compile(r"^(?:python|py)[0-9.]*(?:\.exe)?$", re.IGNORECASE)


def parse_cim_process_lines(
    lines: Iterable[str],
    *,
    exclude_pid: Optional[int] = None,
) -> List[int]:
    """Parse ``<pid>\\t<commandline>`` lines emitted by PowerShell CIM query."""
    pids: List[int] = []
    seen = set()
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line or "\t" not in line:
            continue
        pid_str, cmdline = line.split("\t", 1)
        try:
            pid = int(pid_str.strip())
        except ValueError:
            continue
        if pid <= 0 or (exclude_pid is not None and pid == exclude_pid):
            continue
        if not _SSE2JSON_SCRIPT_RE.search(cmdline):
            continue
        if pid not in seen:
            seen.add(pid)
            pids.append(pid)
    return pids


def parse_wmic_csv_lines(
    lines: Iterable[str],
    *,
    exclude_pid: Optional[int] = None,
) -> List[int]:
    """Parse ``wmic process get processid,commandline /format:csv`` output."""
    pids: List[int] = []
    seen = set()
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line or "," not in line or not _SSE2JSON_SCRIPT_RE.search(line):
            continue
        parts = line.rsplit(",", 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[1].strip())
        except ValueError:
            continue
        if pid <= 0 or (exclude_pid is not None and pid == exclude_pid):
            continue
        if pid not in seen:
            seen.add(pid)
            pids.append(pid)
    return pids


def _resolve_powershell_exe() -> Optional[str]:
    for candidate in ("pwsh", "powershell"):
        found = shutil.which(candidate)
        if found:
            return found
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    default_ps = os.path.join(
        system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if os.path.isfile(default_ps):
        return default_ps
    return None


def find_sse2json_pids(*, self_pid: Optional[int] = None) -> List[int]:
    """Discover running sse2json.py PIDs on Windows (CIM / WMIC fallback) or POSIX."""
    exclude_pid = os.getpid() if self_pid is None else self_pid
    if os.name == "nt":
        ps_exe = _resolve_powershell_exe()
        if ps_exe:
            ps_script = (
                "$ErrorActionPreference='SilentlyContinue'; "
                "Get-CimInstance Win32_Process | Where-Object { "
                "$_.Name -match '^(python|py)[0-9.]*(\\.exe)?$' "
                "-and $_.CommandLine -match '(?<![A-Za-z0-9_])sse2json\\.py\\b' "
                "} | ForEach-Object { \"{0}`t{1}\" -f $_.ProcessId, $_.CommandLine }"
            )
            res = subprocess.run(
                [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if res.returncode == 0 or res.stdout:
                return parse_cim_process_lines(
                    res.stdout.splitlines(), exclude_pid=exclude_pid
                )

        wmic_exe = shutil.which("wmic")
        if wmic_exe:
            res = subprocess.run(
                [
                    wmic_exe,
                    "process",
                    "where",
                    "name like 'python%' or name like 'py%'",
                    "get",
                    "processid,commandline",
                    "/format:csv",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            return parse_wmic_csv_lines(
                res.stdout.splitlines(), exclude_pid=exclude_pid
            )
        raise RuntimeError("Neither PowerShell nor wmic is available to inspect processes.")

    res = subprocess.run(
        ["ps", "-eo", "pid=,args="],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    pids: List[int] = []
    seen = set()
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid_str, args = parts
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if pid <= 0 or pid == exclude_pid:
            continue
        proc_token = os.path.basename(args.split(None, 1)[0])
        if _PYTHON_PROC_RE.match(proc_token) and _SSE2JSON_SCRIPT_RE.search(args):
            if pid not in seen:
                seen.add(pid)
                pids.append(pid)
    return pids


def stop_pid(pid: int) -> bool:
    """Terminate one process PID cleanly; return True if stopped."""
    if os.name == "nt":
        res = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if res.returncode == 0:
            return True
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def main() -> int:
    try:
        pids = find_sse2json_pids()
    except Exception as exc:
        print(f"[stop_proxy] Error discovering processes: {exc}", file=sys.stderr)
        return 1

    killed = 0
    for pid in pids:
        if stop_pid(pid):
            print(f"[stop_proxy] Stopped PID {pid} (sse2json.py)")
            killed += 1
        else:
            print(f"[stop_proxy] Failed to stop PID {pid} (sse2json.py)")
    if killed == 0:
        print("[stop_proxy] No running sse2json.py process found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
