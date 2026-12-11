#!/usr/bin/env python3
"""Collect read-only diagnostics for calls, vibration and App Store installs.

Needs libimobiledevice (ideviceinfo, idevicesyslog). Nothing is changed on the
phone. Obvious personal values are masked, but read the file before sharing it.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

PROCESSES = re.compile(
    r"\b(installd|appstored|itunesstored|fairplayd[.\w]*|amfid|mobileactivationd|"
    r"CommCenter\w*|callservicesd|mediaserverd|audiomxd|FairPlay\w*|AppleMobileFileIntegrity)\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
LONG_NUMBER = re.compile(r"\+?\d{8,}")
LONG_HEX = re.compile(r"\b(?:[0-9a-fA-F]{40}|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16})\b")


def mask(text: str) -> str:
    text = EMAIL.sub("<email>", text)
    text = LONG_HEX.sub("<id>", text)
    return LONG_NUMBER.sub("<number>", text)


def wanted(line: str) -> bool:
    return PROCESSES.search(line) is not None


def info(*options: str) -> str:
    result = subprocess.run(["ideviceinfo", *options], capture_output=True, text=True, timeout=30)
    return result.stdout.strip() or "(not available)"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds", type=int, default=180)
    ap.add_argument("--out", type=Path, default=Path("n66-diagnostics.txt"))
    args = ap.parse_args()
    for tool in ("ideviceinfo", "idevicesyslog"):
        if not shutil.which(tool):
            raise SystemExit(f"[ERROR] {tool} not found (brew install libimobiledevice)")
    report = [f"{key}: {info('-k', key)}" for key in
              ("ProductType", "BuildVersion", "ActivationState", "BasebandVersion", "SIMStatus")]
    report += ["--- data disk usage ---", info("-q", "com.apple.disk_usage")]
    print(f"Recording for {args.seconds} s. Now reproduce: install one app, place one call, "
          "flip the ring/silent switch.", flush=True)
    with tempfile.TemporaryFile("w+", errors="replace") as raw:
        process = subprocess.Popen(["idevicesyslog"], stdout=raw, stderr=subprocess.STDOUT)
        try:
            process.wait(timeout=args.seconds)
        except subprocess.TimeoutExpired:
            pass
        except KeyboardInterrupt:
            pass
        finally:
            process.terminate()
            process.wait()
        raw.seek(0)
        lines = [line.rstrip("\n") for line in raw if wanted(line)]
    report += [f"--- {len(lines)} matching log lines ---", *lines]
    args.out.write_text(mask("\n".join(report)) + "\n")
    print(f"[+] Saved {args.out}")


if __name__ == "__main__":
    main()
