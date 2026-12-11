"""Installation order and resume checks without connecting to a phone."""

import sys
import subprocess
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from n66_flash import install  # noqa: E402


class FlashTests(unittest.TestCase):
    def run_fake_install(self, existing: bool) -> list[str]:
        calls: list[str] = []
        names = ("install-rootfs", "install-cryptex", "install-staged-apps",
                 "install-patches", "install-preboot", "install-finalize")
        stages = {name: {"installation_id": "id"} for name in names} if existing else {}
        if existing:
            stages["reclaim-stock-system"] = {"state": "not-needed"}
        project = types.SimpleNamespace(read_state=lambda: {"stages": stages})
        package = types.ModuleType("plusra1n")
        package.__path__ = []
        modules = {"plusra1n": package}

        def module(name: str, **members):
            item = types.ModuleType("plusra1n." + name)
            item.__dict__.update(members)
            modules[item.__name__] = item

        def action(label: str, stage: str | None = None):
            def run(*_args, **_kwargs):
                calls.append(label)
                if stage:
                    stages[stage] = {"installation_id": "id"}
            return run

        module("haptics_engine", install=action("haptics-engine"))
        module("core", PortError=type("PortError", (Exception,), {}))
        module("install", InstallSSH=lambda *_args: types.SimpleNamespace(script=action("ssh-check")),
               finalize_install=action("finalize", "install-finalize"),
               install_cryptex=action("cryptex", "install-cryptex"),
               install_preboot=action("preboot", "install-preboot"),
               install_rootfs=action("rootfs", "install-rootfs"),
               installation_lock=lambda *_args: nullcontext(),
               reclaim_stock_system=action("reclaim"),
               stage_system_apps=action("apps", "install-staged-apps"),
               system_role_placeholder=action("role"),
               verify_ramdisk=action("verify-ramdisk"),
               verify_target=action("verify-target"))
        module("install_media", verify_media=lambda *_args: "media")
        module("rootfs_patches", install_patches=action("patches", "install-patches"),
               installed_patches_are_current=lambda *_args: True,
               verify_patches=lambda *_args: "patches")
        module("rootfs_source", prepare_patches=action("prepare-patches"))
        module("sshrd", forward=lambda *_args: nullcontext())
        module("system_patches", install=lambda _project, _ssh, name: calls.append(name))

        with patch.dict(sys.modules, modules):
            install(project)
        return calls

    def test_fresh_install_orders_all_stages(self):
        calls = self.run_fake_install(False)
        self.assertLess(calls.index("rootfs"), calls.index("cryptex"))
        self.assertLess(calls.index("cryptex"), calls.index("preboot"))
        self.assertLess(calls.index("preboot"), calls.index("finalize"))
        self.assertLess(calls.index("finalize"), calls.index("backboardd-proximity"))
        self.assertLess(calls.index("virtualaudio-haptics"), calls.index("haptics-engine"))

    def test_real_bundled_imports_before_any_media_or_device_action(self):
        root = Path(__file__).resolve().parents[1]
        # A fresh interpreter checks the real bundled modules, without the fake modules above.
        result = subprocess.run([sys.executable, "-c", """
import sys
from unittest.mock import patch
sys.path[:0] = [sys.argv[1] + '/scripts', sys.argv[1] + '/vendor/plusra1n/src']
from n66_flash import install
class ReachedMedia(Exception): pass
with patch('plusra1n.install_media.verify_media', side_effect=ReachedMedia):
    try:
        install(object())
    except ReachedMedia:
        pass
    else:
        raise AssertionError('Media gate not reached')
""", str(root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_resume_does_not_rewrite_recorded_rootfs_or_cryptex(self):
        calls = self.run_fake_install(True)
        self.assertIn("verify-target", calls)
        self.assertNotIn("reclaim", calls)
        self.assertNotIn("rootfs", calls)
        self.assertNotIn("cryptex", calls)
        self.assertNotIn("preboot", calls)
        self.assertNotIn("finalize", calls)


if __name__ == "__main__":
    unittest.main()
