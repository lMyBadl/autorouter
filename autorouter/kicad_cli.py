"""Thin wrappers around kicad-cli: locate it, upgrade boards, run DRC."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Optional

_DEFAULT_PATHS = [
    r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
    "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli",
    "/usr/bin/kicad-cli",
]


class KicadCliError(RuntimeError):
    pass


def find_kicad_cli() -> str:
    env = os.environ.get("KICAD_CLI")
    if env and os.path.exists(env):
        return env
    w = shutil.which("kicad-cli")
    if w:
        return w
    for p in _DEFAULT_PATHS:
        if os.path.exists(p):
            return p
    raise KicadCliError("kicad-cli not found; set KICAD_CLI to its path")


def kicad_python() -> Optional[str]:
    """KiCad's bundled Python (has pcbnew), next to kicad-cli, if present."""
    try:
        d = os.path.dirname(find_kicad_cli())
    except KicadCliError:
        return None
    for name in ("python.exe", "python3", "python"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return None


DEFAULT_TIMEOUT = 1800      # seconds; DRC with zone refill on a large board is slow


def _run(args: list[str], ok_codes=(0,), timeout: Optional[float] = DEFAULT_TIMEOUT
         ) -> subprocess.CompletedProcess:
    """Run kicad-cli. Output is decoded as UTF-8 (what kicad-cli writes), with
    undecodable bytes replaced, never with the Windows code page."""
    env = dict(os.environ, PYTHONHASHSEED="0")
    try:
        cp = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise KicadCliError(f"{' '.join(args[:3])} timed out after {timeout:.0f} s") from e
    if cp.returncode not in ok_codes:
        raise KicadCliError(f"{' '.join(args[:3])} failed ({cp.returncode}): {cp.stderr.strip() or cp.stdout.strip()}")
    return cp


def version() -> str:
    return _run([find_kicad_cli(), "version"], timeout=60).stdout.strip()


def upgrade(pcb_path: str, timeout: Optional[float] = DEFAULT_TIMEOUT) -> None:
    """Upgrade the board file in place (call it on a copy)."""
    _run([find_kicad_cli(), "pcb", "upgrade", pcb_path], timeout=timeout)


def drc(pcb_path: str, out_json: str, refill_zones: bool = True, save_board: bool = False,
        severity_all: bool = True, timeout: Optional[float] = DEFAULT_TIMEOUT) -> dict:
    """Run DRC; return the parsed JSON report."""
    args = [find_kicad_cli(), "pcb", "drc", "--format", "json", "--units", "mm", "-o", out_json]
    if severity_all:
        args.append("--severity-all")
    if refill_zones:
        args.append("--refill-zones")
    if save_board:
        args.append("--save-board")
    args.append(pcb_path)
    _run(args, ok_codes=(0, 5), timeout=timeout)
    with open(out_json, encoding="utf-8") as f:
        return json.load(f)
