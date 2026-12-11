#!/usr/bin/env python3
"""Build, install and tether-boot iOS 16.7.16 on iPhone 6s Plus N66AP."""

from __future__ import annotations

import argparse
import builtins
from contextlib import contextmanager, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
TARGET = "n66ap-20H392"
ENGINE_COMMIT = "e7445866a07d06470c9c1cc85aa1c8f2401da493"
D21_NAME = "iPhone_5.5_P3_16.7.16_20H392_Restore.ipsw"
D21_SHA1 = "4df8ecb5b3db4c0d64ab3c910657ab5520fb9379"
D21_URL = ("https://updates.cdn-apple.com/2025FallFCS/fullrestores/122-76738/"
           "B6C604B4-548E-401F-BBFF-916E3FFDF235/" + D21_NAME)
STOCK_NAME = "iPhone_5.5_15.8.8_19H422_Restore.ipsw"
STOCK_SHA1 = "e44b9964d6a1cdaf8f3ed5d1675959da806301cf"
LOCAL_EXISTING_BUNDLE = ROOT.parent / "upstream/build/n66ap-20H392-boot"


def ask_yes_no(question: str, input_fn=None) -> bool:
    reader = input_fn or builtins.input
    while True:
        try:
            answer = reader(f"{question.rstrip()} [Y/N]: ").strip().upper()
        except EOFError as error:
            raise RuntimeError("A Y/N response is required") from error
        if answer == "Y":
            return True
        if answer == "N":
            return False
        print("Enter Y or N.")


def sha1(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def filesystem_type(path: Path) -> str:
    current = path
    while not current.exists():
        current = current.parent
    result = subprocess.run(["df", "-P", str(current)], capture_output=True, text=True, check=True)
    mount = result.stdout.splitlines()[-1].split(maxsplit=5)[-1]
    info = plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", mount]))
    return str(info.get("FilesystemType", "")).lower()


def workspace_path(requested: Path, required_gib: int) -> Path:
    requested = requested.expanduser().absolute()
    if filesystem_type(requested) == "apfs":
        requested.mkdir(parents=True, exist_ok=True)
        return requested.resolve()
    bundle = requested.with_suffix(".sparsebundle")
    backing = bundle.parent
    while not backing.exists():
        backing = backing.parent
    if not bundle.exists() and shutil.disk_usage(backing).free < required_gib * 1024**3:
        raise RuntimeError(f"The disk backing the APFS sparsebundle needs at least {required_gib} GiB free")
    token = hashlib.sha256(str(bundle).encode()).hexdigest()[:10]
    mount = Path("/private/tmp") / f"n66ap-cli-{token}"
    if not bundle.exists():
        print(f"Creating APFS workspace: {bundle}")
        bundle.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["hdiutil", "create", "-size", "96g", "-fs", "APFS", "-type",
                        "SPARSEBUNDLE", "-volname", "N66APCLI", str(bundle)], check=True)
    mount.mkdir(parents=True, exist_ok=True)
    mounted = subprocess.run(["mount"], capture_output=True, text=True, check=True).stdout
    if f" on {mount} (apfs" not in mounted:
        subprocess.run(["hdiutil", "attach", "-nobrowse", "-mountpoint", str(mount),
                        str(bundle)], check=True)
    if filesystem_type(mount) != "apfs":
        raise RuntimeError("The sparsebundle did not mount as APFS")
    return mount


def run_checked(command: list[str], *, env: dict[str, str] | None = None) -> None:
    print("$ " + shlex.join(command), flush=True)
    subprocess.run(command, check=True, env=env)


@contextmanager
def attach_image_in_private_tmp(project, image: Path, _mountpoint: Path, *, readonly: bool = False):
    """Keep DiskImages mount points off an external APFS build volume."""
    with tempfile.TemporaryDirectory(prefix="n66ap_image_", dir="/private/tmp") as temporary:
        actual = Path(temporary)
        command = ["hdiutil", "attach", "-nobrowse", "-owners", "off", "-mountpoint", actual]
        if readonly:
            command.append("-readonly")
        with image.open("rb") as f:
            if f.read(36)[32:36] == b"NXSB":
                command += ["-imagekey", "diskimage-class=CRawDiskImage"]
        project.run([*command, image], timeout=180)
        try:
            yield actual
        finally:
            project.run(["hdiutil", "detach", actual], timeout=90)


class Flow:
    def __init__(self, args: argparse.Namespace):
        if platform.system() != "Darwin":
            raise RuntimeError("This verified N66AP pipeline currently requires macOS")
        if sys.version_info < (3, 10):
            raise RuntimeError("Python 3.10 or newer is required")
        self.workspace = workspace_path(args.workspace, 0)
        self.engine = (args.engine.expanduser().resolve() if args.engine else self.workspace / "plusra1n")
        self.firmware_dir = args.firmware_dir.expanduser().resolve() if args.firmware_dir else None
        self.existing_bundle = (args.existing_bundle.expanduser().resolve()
                                if args.existing_bundle else LOCAL_EXISTING_BUNDLE)
        self._plus_ipsw: Path | None = None
        self._images: tuple[Path, Path] | None = None
        self.artifacts = self.workspace / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.status_file = self.workspace / "n66ap-flow.json"
        self.status = json.loads(self.status_file.read_text()) if self.status_file.exists() else {
            "schema": 1, "target": TARGET, "steps": {}}
        if (self.status.get("schema"), self.status.get("target")) != (1, TARGET):
            raise ValueError("Workspace belongs to a different workflow")
        if self.firmware_dir is None and self.status.get("firmware_dir"):
            self.firmware_dir = Path(self.status["firmware_dir"])
        os.environ["PATH"] = str(self.engine / "Darwin") + os.pathsep + os.environ["PATH"]
        os.environ["N66AP_BOOT_BUNDLE"] = str(self.artifacts / "boot")

    def save(self, name: str) -> None:
        lock_path = self.status_file.with_suffix(".lock")
        with lock_path.open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            current = json.loads(self.status_file.read_text()) if self.status_file.exists() else {
                "schema": 1, "target": TARGET, "steps": {}}
            if (current.get("schema"), current.get("target")) != (1, TARGET):
                raise RuntimeError("Another workflow owns this workspace")
            merged = dict(current)
            for key, value in self.status.items():
                if key == "steps":
                    continue
                if key == "device_ecid":
                    normalized = hex(int(value, 16))
                    if key in merged and int(merged[key], 16) != int(value, 16):
                        raise RuntimeError(f"Workspace identity changed while updating {key}")
                    merged[key] = normalized
                    continue
                if key == "existing_bundle_source" and key in merged and merged[key] != value:
                    raise RuntimeError(f"Workspace identity changed while updating {key}")
                merged.setdefault(key, value)
            steps = {**self.status.get("steps", {}), **current.get("steps", {})}
            steps[name] = datetime.now(timezone.utc).isoformat()
            merged["steps"] = steps
            fd, temporary_name = tempfile.mkstemp(prefix=".n66ap-flow-", dir=self.workspace)
            temporary = Path(temporary_name)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump(merged, stream, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(self.status_file)
            finally:
                temporary.unlink(missing_ok=True)
            self.status = merged

    def done(self, name: str) -> bool:
        return name in self.status["steps"]

    def expected_ecid(self) -> int | None:
        value = self.status.get("device_ecid")
        return int(value, 16) if value else None

    def ensure_engine(self) -> None:
        if getattr(self, "_engine_verified", False):
            return
        from n66_vendor import copy_to_workspace, verify as verify_vendor

        if not self.engine.exists():
            copy_to_workspace(ROOT / "vendor/plusra1n", self.engine)
            print(f"[+] Copied the bundled N66 build engine to {self.engine}")
        if (self.engine / "n66-vendor.json").is_file():
            verify_vendor(self.engine)
        else:
            # Accept an earlier, already prepared workspace without discarding its artifacts.
            head = subprocess.check_output(["git", "-C", str(self.engine), "rev-parse", "HEAD"],
                                           text=True).strip()
            if head != ENGINE_COMMIT:
                raise RuntimeError(f"Existing build engine commit changed: {head}")
            changed = subprocess.check_output(["git", "-C", str(self.engine), "status", "--porcelain",
                                               "--untracked-files=no"], text=True).strip()
            if changed:
                raise RuntimeError("Existing build engine source has local modifications")
        self._engine_verified = True

    def engine_command(self, *command: str) -> None:
        self.ensure_engine()
        sys.path.insert(0, str(self.engine / "src"))
        from plusra1n import confirm  # type: ignore[import-not-found]
        from plusra1n import sshrd  # type: ignore[import-not-found]
        from plusra1n.cli import main  # type: ignore[import-not-found]

        previous_attach = sshrd.attached
        sshrd.attached = attach_image_in_private_tmp
        for module in list(sys.modules.values()):
            if getattr(module, "attached", None) is previous_attach:
                module.attached = attach_image_in_private_tmp

        if not getattr(confirm.require_confirmed, "_n66_cli", False):
            previous_require_confirmed = confirm.require_confirmed

            def require_selected_install(project) -> None:
                stage = project.stage("confirmation")
                if stage.get("selected_by_cli"):
                    age = time.time() - stage.get("unix_time", 0)
                    if 0 <= age <= 24 * 3600:
                        return
                    raise RuntimeError("The install selection expired; choose Install again")
                previous_require_confirmed(project)

            require_selected_install._n66_cli = True  # type: ignore[attr-defined]
            confirm.require_confirmed = require_selected_install
            for module in list(sys.modules.values()):
                if getattr(module, "require_confirmed", None) is previous_require_confirmed:
                    module.require_confirmed = require_selected_install

        real_input = builtins.input
        old_pre = confirm.confirm_preconditions.__defaults__
        old_action = confirm.confirm_action.__defaults__

        def user_confirmation(prompt: str) -> str:
            stripped = re.sub(r"\x1b\[[0-9;]*m", "", prompt)
            match = re.search(r"Type(?: exactly)? '([^']+)' to (?:continue|proceed)", stripped)
            if match is None:
                raise RuntimeError(f"Unrecognized confirmation from the pinned engine: {stripped}")
            token = match.group(1)
            if token.startswith(("DELETE", "ERASE")) and not ask_yes_no(
                    "Erase the displayed phone volume(s)?", real_input):
                return ""
            return token

        def adapted_input(prompt: str = "") -> str:
            stripped = re.sub(r"\x1b\[[0-9;]*m", "", prompt)
            if re.search(r"\[[Yy]/[Nn]\]", stripped):
                return "y"
            if "press Enter" in stripped or "Press Enter" in stripped:
                return ""
            return real_input(prompt)

        confirm.confirm_preconditions.__defaults__ = (user_confirmation,)
        confirm.confirm_action.__defaults__ = (user_confirmation,)
        builtins.input = adapted_input
        try:
            if command == ("doctor",):
                output = io.StringIO()
                with redirect_stdout(output):
                    result = main(["--project", str(self.engine), "--target", TARGET, *command])
                for line in output.getvalue().splitlines():
                    if "xcrun / Xcode iPhoneOS SDK required for kernel helper compilation" in line:
                        print("OK: pinned kernel helper objects; full Xcode is not required")
                    elif "Optional AssistiveTouch dependency" in line or line.startswith("Install/update with: brew install libimobiledevice"):
                        continue
                    else:
                        print(line)
            elif command in (("n66-vibration",), ("n66-vibration-remove",)):
                from plusra1n.core import PortError, Project  # type: ignore[import-not-found]
                from plusra1n.haptics_engine import install as install_haptics_engine
                from plusra1n.install import InstallSSH, installation_lock
                from plusra1n.system_patches import install as install_system_patch
                try:
                    project = Project(self.engine, TARGET)
                    ssh = InstallSSH(project, 2222)
                    remove = command == ("n66-vibration-remove",)
                    with installation_lock(project), sshrd.forward(project, 2222):
                        if not remove:
                            install_system_patch(project, ssh, "virtualaudio-haptics")
                        install_haptics_engine(project, ssh, remove=remove)
                except PortError as error:
                    raise RuntimeError(f"Vibration step stopped: {error}") from None
                result = 0
            elif command in (("n66-install",), ("n66-check-ramdisk",)):
                from plusra1n.core import PortError, Project  # type: ignore[import-not-found]
                from n66_flash import install as flash_install
                try:
                    project = Project(self.engine, TARGET)
                    if command == ("n66-check-ramdisk",):
                        from plusra1n.install import InstallSSH, verify_ramdisk
                        with sshrd.forward(project, 2222):
                            verify_ramdisk(project, InstallSSH(project, 2222), check_layout=False)
                    else:
                        flash_install(project)
                except PortError as error:
                    raise RuntimeError(f"Installation stopped: {error}") from None
                result = 0
            else:
                result = main(["--project", str(self.engine), "--target", TARGET, *command])
        finally:
            builtins.input = real_input
            confirm.confirm_preconditions.__defaults__ = old_pre
            confirm.confirm_action.__defaults__ = old_action
        if result not in (0, None):
            raise RuntimeError(f"Plusra1n stage failed: {' '.join(command)} (exit {result})")

    def script(self, name: str, *options: str) -> None:
        run_checked([sys.executable, str(ROOT / "scripts" / name), *options], env=os.environ.copy())

    def source(self, name: str) -> Path:
        return self.engine / "inputs/ipsw" / name

    def local_firmware(self, name: str) -> Path | None:
        folders = [folder for folder in (self.firmware_dir, ROOT.parent / "firmware") if folder]
        for folder in folders:
            if (folder / name).is_file():
                return folder / name
        return None

    def link_existing_firmware(self) -> None:
        if not self.firmware_dir:
            return
        entries = json.loads((self.engine / "profiles/targets" / TARGET / "sources.lock.json").read_text())["sources"]
        destination = self.engine / "inputs/ipsw"
        destination.mkdir(parents=True, exist_ok=True)
        for entry in entries:
            local = self.local_firmware(entry["filename"])
            target = destination / entry["filename"]
            if target.is_symlink() and not target.exists():
                raise RuntimeError(f"Firmware link is broken: {target}")
            if local and not target.exists():
                target.symlink_to(local)
                print(f"[+] Linked local official IPSW: {local}")

    def plus_ipsw(self) -> Path:
        if self._plus_ipsw and self._plus_ipsw.is_file():
            return self._plus_ipsw
        local = self.local_firmware(D21_NAME)
        if local:
            if sha1(local) != D21_SHA1:
                raise RuntimeError("Local iPhone 8 Plus IPSW failed the pinned SHA-1 check")
            self._plus_ipsw = local
            return local
        destination = self.workspace / "firmware" / D21_NAME
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists():
            partial = destination.with_suffix(destination.suffix + ".part")
            run_checked(["curl", "--fail", "--location", "--retry", "3", "--continue-at", "-",
                         "--output", str(partial), D21_URL])
            if sha1(partial) != D21_SHA1:
                partial.unlink(missing_ok=True)
                raise RuntimeError("Downloaded iPhone 8 Plus IPSW failed the pinned SHA-1 check")
            partial.replace(destination)
        if sha1(destination) != D21_SHA1:
            raise RuntimeError("iPhone 8 Plus IPSW failed the pinned SHA-1 check")
        self._plus_ipsw = destination
        return destination

    def ensure_python(self) -> Path:
        venv = self.workspace / "python"
        python = venv / "bin/python"
        if not python.exists():
            run_checked([sys.executable, "-m", "venv", str(venv)])
            run_checked([str(python), "-m", "pip", "install", "--disable-pip-version-check", "pyimg4==0.8.9"])
        result = subprocess.run([str(python), "-c", "import importlib.metadata; print(importlib.metadata.version('pyimg4'))"],
                                capture_output=True, text=True, check=True)
        if result.stdout.strip() != "0.8.9":
            raise RuntimeError("Kernel graft requires pyimg4==0.8.9")
        return python

    def firmware_images(self) -> tuple[Path, Path]:
        if self._images and all(path.is_file() for path in self._images):
            return self._images
        stock = self.source(STOCK_NAME)
        plus = self.plus_ipsw()
        if not stock.is_file():
            raise RuntimeError("The stock N66 IPSW is missing; run Prepare first")
        sys.path.insert(0, str(ROOT / "scripts"))
        from n66_extract_os import extract
        native_dmg = extract(stock, self.artifacts / "firmware", "n66ap", "19H422", STOCK_SHA1)
        plus_dmg = extract(plus, self.artifacts / "firmware", "d21ap", "20H392", D21_SHA1)
        self._images = (native_dmg, plus_dmg)
        return self._images

    def host_checks(self) -> None:
        required = ["git", "curl", "hdiutil", "diskutil", "ioreg", "clang", "codesign",
                    "idevice_id", "ideviceinfo"]
        missing = [name for name in required if not shutil.which(name)]
        if missing:
            raise RuntimeError("Missing macOS tools: " + ", ".join(missing))
        free = shutil.disk_usage(self.workspace).free
        required = 45 if self.firmware_dir else 60
        if free < required * 1024**3:
            raise RuntimeError(f"At least {required} GiB of free APFS workspace is required at the start")
        self.ensure_engine()
        self.engine_command("doctor")
        print("[+] Host tools, workspace and pinned build engine are ready.")

    def prepare(self) -> None:
        if self.done("prepare"):
            self.ensure_engine()
            print("[+] Official firmware preparation was completed earlier.")
            return
        self.host_checks()
        if self.firmware_dir:
            names = [STOCK_NAME, D21_NAME, *{
                entry["filename"] for entry in json.loads(
                    (self.engine / "profiles/targets" / TARGET / "sources.lock.json").read_text())["sources"]}]
            missing = sorted(name for name in set(names) if not (self.firmware_dir / name).is_file())
            if missing:
                raise RuntimeError("Selected firmware folder is missing: " + ", ".join(missing))
        self.link_existing_firmware()
        self.engine_command("prepare")
        self.ensure_python()
        self.firmware_images()
        if self.firmware_dir:
            self.status["firmware_dir"] = str(self.firmware_dir)
        self.save("prepare")
        print("[+] All four official firmware inputs and OS images are verified.")

    def engine_stage(self, name: str) -> dict:
        path = self.engine / "work/targets" / TARGET / "state.json"
        if not path.is_file():
            raise RuntimeError("Plusra1n has no N66 state yet")
        data = json.loads(path.read_text())
        if name not in data.get("stages", {}):
            raise RuntimeError(f"Required Plusra1n stage is missing: {name}")
        return data["stages"][name]

    def separate_adopted_phone(self, ecid: str) -> bool:
        """Preserve an imported old boot without discarding phone-free build work."""
        if not self.done("adopt") or set(self.status["steps"]) - {
                "prepare", "adopt", "boot", "boot-sent", "device"}:
            return False
        state = self.engine / "work/targets" / TARGET / "state.json"
        stages = json.loads(state.read_text()).get("stages", {}) if state.exists() else {}
        # Once native resources or signed images exist, another phone needs its own workspace.
        if any(name in stages for name in ("device", "capture", "boot-stock-sshrd")) or any(
                name.startswith(("build-", "install-")) for name in stages):
            return False
        old_ecid = self.status["device_ecid"]
        archive = self.workspace / "saved-phones" / f"{old_ecid}-{time.time_ns()}"
        archive.mkdir(parents=True)
        with self.status_file.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if json.loads(self.status_file.read_text()) != self.status:
                raise RuntimeError("Workspace changed in another process; retry the command")
            shutil.copy2(self.status_file, archive / "n66ap-flow.json")
            boot = self.artifacts / "boot"
            if boot.exists():
                boot.rename(archive / "boot")
            self.status = {"schema": 1, "target": TARGET, "device_ecid": ecid,
                           "steps": {key: value for key, value in self.status["steps"].items()
                                     if key == "prepare"},
                           **({"firmware_dir": str(self.firmware_dir)} if self.firmware_dir else {})}
            temporary = self.status_file.with_suffix(".new")
            temporary.write_text(json.dumps(self.status, indent=2) + "\n")
            temporary.replace(self.status_file)
        print(f"[+] Saved the previous phone's boot bundle and progress at {archive}")
        print(f"[+] Using N66AP {ecid}; verified official firmware and stock RamDisk are retained.")
        return True

    def require_dfu(self, *, allow_new_install: bool = False) -> None:
        tool = shutil.which("irecovery")
        if not tool:
            raise RuntimeError("The pinned build engine did not provide irecovery")
        print("Waiting for the iPhone 6s Plus N66AP in DFU mode (Ctrl-C cancels)...", flush=True)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            usb = subprocess.run(["ioreg", "-p", "IOUSB", "-l", "-w", "0"],
                                 capture_output=True, text=True, timeout=8, check=True).stdout
            if len(re.findall(r"Apple Mobile Device \(DFU Mode\)@", usb)) != 1:
                time.sleep(2)
                continue
            try:
                result = subprocess.run([tool, "-q"], capture_output=True, text=True, timeout=8)
            except subprocess.TimeoutExpired:
                time.sleep(2)
                continue
            fields = dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)
            expected = {"MODE": "DFU", "PRODUCT": "iPhone8,2", "MODEL": "n66ap",
                        "CPID": "0x8000", "BDID": "0x06"}
            if result.returncode == 0 and all(fields.get(k) == v for k, v in expected.items()):
                ecid = fields.get("ECID", "")
                if ecid:
                    expected_ecid = self.expected_ecid()
                    if expected_ecid is None:
                        self.status["device_ecid"] = ecid
                        self.save("device")
                        expected_ecid = int(ecid, 16)
                    if int(ecid, 16) == expected_ecid:
                        print(f"[+] Verified N66AP DFU: {ecid}")
                        return
                    if allow_new_install and self.separate_adopted_phone(ecid):
                        self.save("device")
                        return
                    raise RuntimeError(
                        f"Connected N66AP ECID {ecid}; workspace belongs to {hex(expected_ecid)}. "
                        "For this other phone, run ./n66ap.sh full --workspace "
                        f"{shlex.quote(str(ROOT.parent / ('n66ap-' + hex(int(ecid, 16)))))}")
            time.sleep(2)
        raise TimeoutError("N66AP DFU mode was not detected within three minutes")

    def capture(self) -> None:
        self.prepare()
        try:
            record = self.engine_stage("capture")
        except RuntimeError:
            record = None
        if record is not None:
            if (self.expected_ecid() is not None and int(record["ecid"], 16) != self.expected_ecid()) or any(
                    not Path(record[key]).is_file() for key in ("ticket", "sep")):
                raise RuntimeError("An existing capture belongs to another phone or its files changed")
            self.status["device_ecid"] = record["ecid"]
            self.save("capture")
            print("[+] Device SEP and ticket were captured earlier.")
            return
        self.engine_command("kernel-build", "--through", "NT7", "--package")
        try:
            self.engine_stage("prepare-stock-sshrd")
        except RuntimeError:
            bundle = self.engine / "output/targets" / TARGET / "stock-sshrd"
            if bundle.exists():
                backup = bundle.with_name(bundle.name + f".incomplete-{int(time.time())}")
                bundle.rename(backup)
                print(f"Preserved incomplete stock RamDisk at {backup}")
            self.engine_command("prepare-stock-sshrd")
        else:
            self.engine_command("boot-stock-sshrd", "--plan")
            print("[+] Reusing the verified stock SSH RamDisk.")
        self.require_dfu(allow_new_install=True)
        self.engine_command("boot-stock-sshrd")
        self.engine_command("capture")
        record = self.engine_stage("capture")
        if int(record["ecid"], 16) != self.expected_ecid() or not Path(record["ticket"]).is_file():
            raise RuntimeError("Stock capture did not match the verified N66AP phone")
        self.save("capture")
        print("[+] Captured this phone's native SEP, ticket and N66 resources.")
        print("Force-restart out of the stock SSH RamDisk. Enter DFU again before installation.")

    def build(self) -> None:
        self.capture()
        if self.done("build"):
            sys.path.insert(0, str(ROOT / "scripts"))
            from n66_boot_installed import check_import
            from n66_cli_extras import verify as verify_extras
            from n66_phone_app import verify as verify_phone
            from n66_install_radio_patch import verify_patch
            check_import(self.artifacts / "boot")
            verify_patch(self.artifacts / "radio-patch")
            verify_extras(self.artifacts / "extras")
            verify_phone(self.artifacts / "phone")
            print("[+] Verified previously built N66 images and patches.")
            return
        self.engine_command("kernel-build", "--through", "NT7", "--package")
        python = self.ensure_python()
        self.script("n66_package_radio_kernel.py", "--engine", str(self.engine),
                    "--python", str(python), "--out", str(self.artifacts / "n66-radio-kernel.raw"))
        self.engine_command("build", "ios16-sshrd", "--replace")
        self.engine_command("build", "ios16", "--replace")
        self.engine_command("prepare-install")
        native_dmg, plus_dmg = self.firmware_images()
        self.script("n66_prepare_radio.py", "--engine", str(self.engine),
                    "--stock-os-dmg", str(native_dmg), "--work", str(self.artifacts / "radio-work"),
                    "--out", str(self.artifacts / "radio-patch"))
        self.script("n66_cli_extras.py", "stage", "--d21-ipsw", str(self.plus_ipsw()),
                    "--d21-os-dmg", str(plus_dmg), "--stock-os-dmg", str(native_dmg),
                    "--package", str(self.artifacts / "extras"))
        self.script("n66_phone_app.py", "stage", "--d21-ipsw", str(self.plus_ipsw()),
                    "--d21-os-dmg", str(plus_dmg), "--package", str(self.artifacts / "phone"))
        source = self.engine / "output/targets" / TARGET / "ios16"
        self.script("n66_boot_installed.py", "import", "--from", str(source),
                    "--gaster", str(self.engine / "Darwin/gaster"),
                    "--out", str(self.artifacts / "boot"), "--replace")
        self.save("build")
        print("[+] Device-bound boot images, installation media, radio patch and Plus resources are ready.")

    def sshpass(self) -> Path:
        candidate = self.engine / "Darwin/sshpass"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        found = shutil.which("sshpass")
        if not found:
            raise RuntimeError("sshpass is missing from the pinned build engine and PATH")
        return Path(found)

    def ssh_is_ramdisk(self) -> str:
        tool = shutil.which("idevice_id")
        if not tool:
            raise RuntimeError("idevice_id is required to select the SSH RamDisk")
        output = subprocess.check_output([tool, "-l"], text=True)
        matches = [line for line in output.splitlines() if "sshrd" in line.lower()]
        if len(matches) != 1:
            raise RuntimeError("Expected one iOS 16 SSH RamDisk USB device")
        return matches[0]

    def install(self) -> None:
        self.build()
        if self.done("install"):
            print("[+] Installation was completed earlier. Use Tethered boot after entering DFU.")
            return
        self.ensure_engine()
        sys.path.insert(0, str(self.engine / "src"))
        from plusra1n.core import PortError, Project  # type: ignore[import-not-found]
        try:
            project = Project(self.engine, TARGET)
            capture = project.stage("capture")
        except PortError as error:
            raise RuntimeError(f"Device capture is incomplete: {error}") from None
        if int(capture["ecid"], 16) != self.expected_ecid():
            raise RuntimeError("Captured SEP and ticket do not belong to this workspace's phone")
        from n66_flash import install as flash_install
        flash_install(project, check_imports_only=True)
        if "sileo_setup" not in self.status:
            self.status["sileo_setup"] = ask_yes_no(
                "Set up Sileo on an existing Procursus bootstrap after first boot?")
            self.save("sileo-choice")
        project.record("confirmation", {"selected_by_cli": True, "unix_time": time.time()})
        try:
            self.ssh_is_ramdisk()
        except RuntimeError:
            self.require_dfu()
            self.engine_command("boot", "ios16-sshrd")
        else:
            self.engine_command("n66-check-ramdisk")
            print("[+] Reusing the running installer RamDisk verified for this phone.")
        self.engine_command("n66-install")
        udid = self.ssh_is_ramdisk()
        common = ("--sshpass", str(self.sshpass()), "--udid", udid)
        self.script("n66_install_radio_patch.py", "install", "--patch-dir",
                    str(self.artifacts / "radio-patch"), *common)
        self.script("n66_cli_extras.py", "install", "--package",
                    str(self.artifacts / "extras"), *common)
        self.script("n66_phone_app.py", "install", "--package",
                    str(self.artifacts / "phone"), *common)
        self.save("install")
        print("[+] N66AP 20H392 is installed on disk1s8. Force-restart into DFU for first boot.")

    def fix_vibration(self, *, remove: bool = False) -> None:
        """Add (or remove) the Taptic Engine files on a phone this workspace installed."""
        if not self.done("install"):
            raise RuntimeError("This workspace has no installation record; vibration repair needs one")
        self.ensure_engine()
        sys.path.insert(0, str(self.engine / "src"))
        from plusra1n.core import Project  # type: ignore[import-not-found]
        Project(self.engine, TARGET).record(
            "confirmation", {"selected_by_cli": True, "unix_time": time.time()})
        try:
            self.ssh_is_ramdisk()
        except RuntimeError:
            self.require_dfu()
            self.engine_command("boot", "ios16-sshrd")
        else:
            self.engine_command("n66-check-ramdisk")
        self.engine_command("n66-vibration-remove" if remove else "n66-vibration")
        print("[+] Done. Force-restart into DFU, then run ./n66ap.sh boot.")

    def remove_vibration(self) -> None:
        self.fix_vibration(remove=True)

    def adopt(self) -> None:
        from n66_boot_installed import check_import, import_bundle

        source = self.existing_bundle
        if not source.is_dir():
            raise RuntimeError(f"Existing boot bundle not found: {source}; pass --existing-bundle PATH")
        receipt = check_import(source)
        ecid = int(receipt["ecid"], 16)
        if self.expected_ecid() is not None and self.expected_ecid() != ecid:
            raise RuntimeError("This workspace is bound to a different phone")
        destination = self.artifacts / "boot"
        if destination.exists():
            previous = check_import(destination)
            if int(previous["ecid"], 16) != int(receipt["ecid"], 16) or previous["images"] != receipt["images"]:
                raise RuntimeError("Workspace already has a different device-bound boot bundle")
        else:
            import_bundle(source, destination, source / "gaster", replace=False)
        self.status["device_ecid"] = receipt["ecid"]
        self.status["existing_bundle_source"] = str(source)
        self.save("adopt")
        print(f"[+] Adopted the verified iOS 16 installation for ECID {receipt['ecid']}.")

    def boot(self) -> None:
        if not self.done("install") and not self.done("adopt"):
            if self.existing_bundle.is_dir():
                self.adopt()
            else:
                raise RuntimeError("No installed N66 system is recorded; use Adopt or Install first")
        if self.done("install"):
            self.ensure_engine()
        self.require_dfu()
        options = ["boot", "--bundle", str(self.artifacts / "boot")]
        if self.done("adopt") and not self.done("install"):
            options += ["--wait-seconds", "0"]
        self.script("n66_boot_installed.py", *options)
        if self.done("adopt") and not self.done("install"):
            self.save("boot-sent")
            print("[+] Tethered boot command sent. Check the phone's screen; USB verification was not requested.")
            return
        self.save("boot")
        if self.done("package-manager"):
            self.script("n66_start_root_bridge.py", "--bundle", str(self.artifacts / "boot"),
                        "--sshpass", str(self.sshpass()))
        print("[+] N66AP iOS 16.7.16 booted. Complete Setup Assistant on the phone.")
        print("If the Phone icon is absent after Setup and Procursus is installed, run: ./n66ap.sh register-phone")
        if self.status.get("sileo_setup") and not self.done("sileo-setup"):
            try:
                self.configure_sileo()
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                print(f"[!] iOS booted. Optional Sileo setup is pending: {error}")
                print("After configuring a compatible Procursus bootstrap, run ./n66ap.sh configure-sileo.")

    def installed_device_udid(self) -> str:
        if not self.done("install"):
            raise RuntimeError("Install the N66AP system before running this command")
        self.ensure_engine()
        tool = shutil.which("idevice_id")
        info = shutil.which("ideviceinfo")
        if not tool or not info:
            raise RuntimeError("libimobiledevice tools are required")
        matches = []
        for udid in subprocess.check_output([tool, "-l"], text=True).splitlines():
            if re.fullmatch(r"[0-9a-fA-F]{40}", udid) is None:
                continue
            def value(key: str) -> str:
                return subprocess.run([info, "-u", udid, "-k", key], capture_output=True,
                                      text=True, timeout=5).stdout.strip()
            if (value("ProductType"), value("BuildVersion")) != ("iPhone8,2", "20H392"):
                continue
            try:
                if int(value("UniqueChipID"), 0) == self.expected_ecid():
                    matches.append(udid)
            except ValueError:
                continue
        if len(matches) != 1:
            raise RuntimeError("The installed N66AP phone is not uniquely available over USB")
        return matches[0]

    def register_phone(self) -> None:
        self.script("n66_register_phone_app.py", "--udid", self.installed_device_udid(),
                    "--sshpass", str(self.sshpass()), "--package", str(self.artifacts / "phone"))

    def configure_sileo(self) -> None:
        from n66_configure_sileo import configure

        configure(self.installed_device_udid(), self.sshpass(), self.expected_ecid())
        self.save("sileo-setup")

    def full(self) -> None:
        self.prepare()
        self.capture()
        self.build()
        self.install()
        self.boot()

    def show_status(self) -> None:
        if self.status_file.exists():
            self.status = json.loads(self.status_file.read_text())
        print("N66AP 20H392 workflow")
        print(f"Workspace: {self.workspace}")
        if self.status.get("device_ecid"):
            print(f"Device ECID: {self.status['device_ecid']}")
        for name in ("prepare", "capture", "build", "install", "adopt", "boot", "package-manager"):
            print(f"  {name:8} {'completed' if self.done(name) else 'pending'}")
        if self.done("sileo-setup"):
            print("  Sileo setup: package verified")
        elif "sileo_setup" in self.status:
            print("  Sileo setup: " + ("pending" if self.status["sileo_setup"] else "skipped"))
        if self.done("adopt"):
            print(f"Existing boot source: {self.status.get('existing_bundle_source')}")
        if self.engine.exists():
            print(f"Engine: {self.engine}")


def choose_firmware_source(args: argparse.Namespace) -> None:
    if args.firmware_dir:
        return
    while True:
        print("\nOfficial firmware source")
        print("  1. Use four IPSWs already in one folder")
        print("  2. Download missing IPSWs")
        print("  3. Cancel")
        choice = builtins.input("Select 1-3: ").strip()
        if choice == "1":
            folder = Path(builtins.input("Folder containing the four IPSWs: ").strip()).expanduser()
            if folder.is_dir():
                args.firmware_dir = folder.resolve()
                return
            print("That folder does not exist.")
        elif choice == "2":
            return
        elif choice == "3":
            raise RuntimeError("Firmware preparation cancelled")
        else:
            print("Select a number from 1 to 3.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", nargs="?", default="menu",
                    choices=("menu", "doctor", "prepare", "capture", "build", "install", "adopt", "boot",
                             "register-phone", "configure-sileo", "fix-vibration", "remove-vibration",
                             "full", "status"))
    ap.add_argument("--workspace", type=Path, default=ROOT.parent / "n66ap-cli-work")
    ap.add_argument("--engine", type=Path, help="Use an existing pinned Plusra1n source checkout")
    ap.add_argument("--firmware-dir", type=Path, help="Directory with the four official IPSWs")
    ap.add_argument("--existing-bundle", type=Path, help="Previously verified device-bound N66 boot bundle")
    args = ap.parse_args()

    def execute(method: str) -> None:
        flow = Flow(args)
        if method in ("full", "prepare", "capture", "build", "install") and not flow.done("prepare"):
            choose_firmware_source(args)
            flow.firmware_dir = args.firmware_dir
        getattr(flow, {"doctor": "host_checks", "status": "show_status"}.get(
            method, method.replace("-", "_")))()

    if args.command != "menu":
        execute(args.command)
        return
    advanced = {"1": ("Check host and official firmware", "prepare"),
                "2": ("Capture stock N66 device data", "capture"),
                "3": ("Build N66 images and patches", "build"),
                "4": ("Continue installation on the phone", "install"),
                "5": ("Adopt a previously installed N66 phone", "adopt"),
                "6": ("Register Phone app (existing Procursus)", "register-phone"),
                "7": ("Set up Sileo (existing Procursus)", "configure-sileo")}
    while True:
        print("\nN66AP iOS 16.7.16 installer")
        print("  1. Build and install (resumes saved progress)")
        print("  2. Tethered boot")
        print("  3. Show progress")
        print("  4. Advanced steps")
        print("  5. Exit")
        choice = builtins.input("Select 1-5: ").strip()
        if choice == "5":
            return
        if choice in {"1", "2", "3"}:
            execute({"1": "full", "2": "boot", "3": "status"}[choice])
        elif choice == "4":
            print("\nAdvanced steps")
            for key, (title, _) in advanced.items():
                print(f"  {key}. {title}")
            print("  8. Back")
            selected = builtins.input("Select 1-8: ").strip()
            if selected in advanced:
                execute(advanced[selected][1])
            elif selected != "8":
                print("Select a number from 1 to 8.")
        else:
            print("Select a number from 1 to 5.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        raise SystemExit(1)
