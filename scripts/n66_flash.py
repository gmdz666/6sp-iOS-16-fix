"""Install the prepared N66 system using the source bundled in this repository.

The low-level APFS operations live in vendor/plusra1n/src/plusra1n/install.py.
This driver owns the N66 installation order and its restart checkpoints.
"""

from __future__ import annotations


def install(project, *, port: int = 2222, check_imports_only: bool = False) -> None:
    from plusra1n.core import PortError
    from plusra1n.haptics_engine import install as install_haptics_engine
    from plusra1n.install import (
        InstallSSH, finalize_install, install_cryptex, install_preboot,
        install_rootfs, installation_lock, reclaim_stock_system,
        stage_system_apps, system_role_placeholder, verify_ramdisk,
        verify_target,
    )
    from plusra1n.install_media import verify_media
    from plusra1n.rootfs_patches import (
        install_patches, installed_patches_are_current,
        verify_patches,
    )
    from plusra1n.rootfs_source import prepare_patches
    from plusra1n.sshrd import forward
    from plusra1n.system_patches import install as install_system_patch

    if check_imports_only:
        return

    # Verify all host-side inputs before connecting to the phone.
    media = verify_media(project)
    try:
        patches = verify_patches(project)
    except PortError:
        with installation_lock(project):
            prepare_patches(project)
        patches = verify_patches(project)

    ssh = InstallSSH(project, port)
    with installation_lock(project), forward(project, port):
        verify_ramdisk(project, ssh, check_layout=False)
        stages = project.read_state()["stages"]
        if "reclaim-stock-system" not in stages and "install-rootfs" not in stages:
            reclaim_stock_system(project, ssh, media)
            stages = project.read_state()["stages"]
        else:
            verify_ramdisk(project, ssh)
        current = stages.get("install-rootfs", {}).get("installation_id")

        def done(name: str) -> bool:
            if current is None or stages.get(name, {}).get("installation_id") != current:
                return False
            if name == "install-patches":
                return installed_patches_are_current(project, patches)
            return True

        if current is None:
            install_rootfs(project, ssh, media)
            stages = project.read_state()["stages"]
            current = stages["install-rootfs"]["installation_id"]
        else:
            verify_target(project, ssh)
            print("[+] Reusing the installed disk1s8 system volume.", flush=True)

        if not done("install-cryptex"):
            install_cryptex(project, ssh, media)
            stages = project.read_state()["stages"]
        if not done("install-staged-apps"):
            try:
                stage_system_apps(project, ssh)
            except PortError as error:
                print(f"[WARN] Apple app staging needs repair after boot: {error}", flush=True)
            stages = project.read_state()["stages"]
        if not done("install-patches"):
            ssh.script("[ -x /usr/local/bin/dropbearkey ]\n")
            install_patches(project, ssh, patches, with_ssh=True)
            stages = project.read_state()["stages"]
        if not done("install-preboot"):
            install_preboot(project, ssh)
            stages = project.read_state()["stages"]
        if not done("install-finalize"):
            finalize_install(project, ssh)
        system_role_placeholder(project, ssh)
        for name in ("backboardd-proximity", "virtualaudio-haptics"):
            install_system_patch(project, ssh, name)
        # The VirtualAudio patch alone is not enough: the Taptic Engine also needs
        # its actuator tuning files, which the vendored engine adds separately.
        install_haptics_engine(project, ssh)
