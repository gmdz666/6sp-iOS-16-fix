#!/usr/bin/env python3
"""Copy libTelephonyUtilDynamic's code from the stock 15.8.8 and ported 16.7.16 caches.

macOS only for --workspace (it mounts the stock OS image read-only). Reads your
own extracted firmware; nothing on the phone is touched. Output: one small zip.
"""

from __future__ import annotations

import argparse
import mmap
import plistlib
import struct
import subprocess
import tempfile
import zipfile
from pathlib import Path

LIBRARY = b"/usr/lib/libTelephonyUtilDynamic.dylib"
CACHE_MAGIC = b"dyld_v1   arm64"
MACHO = struct.pack("<I", 0xFEEDFACF)


def text_segment(data, at: int) -> bytes | None:
    """Return __TEXT if the Mach-O header at `at` is the wanted dylib."""
    if at + 32 > len(data):
        return None
    cpu, _, filetype, count, size = struct.unpack_from("<5I", data, at + 4)
    if cpu != 0x0100000C or filetype != 6 or count > 256 or at + 32 + size > len(data):
        return None
    command_at, end = at + 32, at + 32 + size
    wanted, length = False, 0
    for _ in range(count):
        if command_at + 8 > end:
            return None
        command, width = struct.unpack_from("<2I", data, command_at)
        if width < 8 or command_at + width > end:
            return None
        if command == 0xD:  # LC_ID_DYLIB
            name = struct.unpack_from("<I", data, command_at + 8)[0]
            wanted = data[command_at + name:command_at + width].split(b"\0")[0] == LIBRARY
        if command == 0x19 and data[command_at + 8:command_at + 24].rstrip(b"\0") == b"__TEXT":
            length = struct.unpack_from("<Q", data, command_at + 48)[0]
        command_at += width
    if not wanted or not 0 < length <= 32 * 1024**2 or at + length > len(data):
        return None
    return bytes(data[at:at + length])


def find_library(files: list[Path]) -> bytes:
    for path in files:
        if not path.is_file() or path.stat().st_size < 512:
            continue
        with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if data[:len(CACHE_MAGIC)] != CACHE_MAGIC:
                continue
            at = data.find(MACHO)
            while at >= 0:
                found = text_segment(data, at)
                if found:
                    return found
                at = data.find(MACHO, at + 4)
    raise SystemExit("[ERROR] libTelephonyUtilDynamic was not found in the given cache files")


def stock_library(firmware: Path) -> bytes:
    for image in sorted(firmware.glob("*.dmg")):
        with tempfile.TemporaryDirectory(prefix="n66_dump_", dir="/private/tmp") as mount:
            subprocess.run(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount,
                            str(image)], check=True, stdout=subprocess.DEVNULL)
            try:
                version = plistlib.loads(
                    (Path(mount) / "System/Library/CoreServices/SystemVersion.plist").read_bytes())
                if version.get("ProductBuildVersion") != "19H422":
                    continue
                folder = Path(mount) / "System/Library/Caches/com.apple.dyld"
                return find_library(sorted(folder.glob("dyld_shared_cache_arm64*")))
            finally:
                subprocess.run(["hdiutil", "detach", mount], check=True, stdout=subprocess.DEVNULL)
    raise SystemExit(f"[ERROR] No 15.8.8 (19H422) OS image in {firmware}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workspace", type=Path, required=True, help="Usually ../n66ap-cli-work")
    ap.add_argument("--out", type=Path, default=Path("n66-telephony-dump.zip"))
    args = ap.parse_args()
    artifacts = args.workspace.expanduser().resolve() / "artifacts"
    ported = find_library([artifacts / "radio-work/dyld_shared_cache_arm64.05.original"])
    stock = stock_library(artifacts / "firmware")
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("telephony-15.8.8.text", stock)
        archive.writestr("telephony-16.7.16.text", ported)
    print(f"[+] Saved {args.out}")


if __name__ == "__main__":
    main()
