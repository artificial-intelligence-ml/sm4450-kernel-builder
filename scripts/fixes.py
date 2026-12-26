from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class FixError(RuntimeError):
    pass


@dataclass(frozen=True)
class FixesConfig:
    patches_dir: str = "patches"
    finasu_susfs_abi: bool = True
    susfs_unused_fn_cflag: bool = True
    strip_gki_protected_exports: bool = True
    strip_vendor_localversion: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FixesConfig:
        return cls(
            patches_dir=str(data.get("patches_dir", "patches")),
            finasu_susfs_abi=bool(data.get("finasu_susfs_abi", True)),
            susfs_unused_fn_cflag=bool(data.get("susfs_unused_fn_cflag", True)),
            strip_gki_protected_exports=bool(data.get("strip_gki_protected_exports", True)),
            strip_vendor_localversion=bool(data.get("strip_vendor_localversion", True)),
        )


class FixManager:
    def __init__(self, cfg: FixesConfig, repo_root: Path, log_fn: Callable[[str], None]) -> None:
        self.cfg = cfg
        self.repo_root = repo_root
        self.log = log_fn
        self.applied: list[str] = []

    @staticmethod
    def _append_unique_line(file_path: Path, marker: str, line_to_add: str) -> bool:
        content = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
        if marker in content:
            return False
        sep = "" if (not content or content.endswith("\n")) else "\n"
        file_path.write_text(f"{content}{sep}\n{line_to_add}\n", encoding="utf-8")
        return True

    def apply_susfs_fixes(self, kroot: Path, finasu_dest: Path | None) -> None:
        if self.cfg.susfs_unused_fn_cflag:
            makefile = kroot / "fs" / "Makefile"
            if self._append_unique_line(makefile, "CFLAGS_susfs.o", "CFLAGS_susfs.o += -Wno-unused-function"):
                self.applied.append("susfs_unused_fn_cflag")
                self.log("[+] Fix applied: CFLAGS_susfs.o += -Wno-unused-function")

        if self.cfg.strip_gki_protected_exports:
            removed = False
            for abi_file in (
                kroot / "android" / "abi_gki_protected_exports_aarch64",
                kroot / "android" / "abi_gki_protected_exports_x86_64",
            ):
                if abi_file.exists():
                    abi_file.unlink()
                    removed = True
            if removed:
                self.applied.append("strip_gki_protected_exports")
                self.log("[+] Fix applied: removed GKI protected ABI export lists")

        if self.cfg.finasu_susfs_abi and finasu_dest:
            self._fix_finasu_susfs_abi(
                finasu_dest / "kernel" / "feature" / "path_hide.c",
                kroot / "fs" / "susfs.c",
            )

    def _fix_finasu_susfs_abi(self, path_hide: Path, susfs_c: Path) -> None:
        if not (path_hide.exists() and susfs_c.exists()):
            return
        ph = path_hide.read_text(encoding="utf-8")
        susfs = susfs_c.read_text(encoding="utf-8")
        orig = ph

        has_fuse_fn = bool(re.search(r"\bsusfs_is_fuse_dirent_sus_path\s*\([^;{]*\)\s*\{", susfs))
        has_inode_1arg = bool(re.search(r"\bsusfs_is_inode_sus_path\s*\(\s*struct\s+inode\s*\*", susfs))
        has_inode_2arg = bool(re.search(r"\bsusfs_is_inode_sus_path\s*\(\s*struct\s+mnt_idmap\s*\*", susfs))

        if not has_fuse_fn:
            ph = re.sub(
                r"^[ \t]*extern\s+bool\s+susfs_is_fuse_dirent_sus_path\s*\([^;]*\);\s*\n",
                "",
                ph,
                flags=re.MULTILINE,
            )
            ph = re.sub(r"return\s+susfs_is_fuse_dirent_sus_path\s*\([^;]*\);", "return false;", ph)
            if "susfs_is_fuse_dirent_sus_path" in ph:
                raise FixError("Failed to remove unresolved susfs_is_fuse_dirent_sus_path in path_hide.c")

        if has_inode_1arg and not has_inode_2arg:
            decl_pat = re.compile(
                r"#if\s+LINUX_VERSION_CODE\s*>=\s*KERNEL_VERSION\(\s*6\s*,\s*6\s*,\s*0\s*\)\s*\n"
                r"extern\s+bool\s+susfs_is_inode_sus_path\s*\(\s*struct\s+mnt_idmap\s*\*[^;]*;\s*\n"
                r"#else\s*\n"
                r"extern\s+bool\s+susfs_is_inode_sus_path\s*\(\s*struct\s+inode\s*\*[^;]*;\s*\n"
                r"#endif"
            )
            call_pat = re.compile(
                r"#if\s+LINUX_VERSION_CODE\s*>=\s*KERNEL_VERSION\(\s*6\s*,\s*6\s*,\s*0\s*\)\s*\n"
                r"([ \t]*)hidden\s*=\s*susfs_is_inode_sus_path\s*\(\s*file_mnt_idmap\([^)]*\)\s*,\s*inode\s*\);\s*\n"
                r"#else\s*\n"
                r"[ \t]*hidden\s*=\s*susfs_is_inode_sus_path\s*\(\s*inode\s*\);\s*\n"
                r"#endif"
            )
            ph = decl_pat.sub("extern bool susfs_is_inode_sus_path(struct inode *inode);", ph)
            ph = call_pat.sub(r"\1hidden = susfs_is_inode_sus_path(inode);", ph)
            if re.search(r"susfs_is_inode_sus_path\s*\([^,)]*,", ph):
                raise FixError("Failed to fix 2-arg susfs_is_inode_sus_path mismatch in path_hide.c")

        if ph != orig:
            path_hide.write_text(ph, encoding="utf-8")
            self.applied.append("finasu_susfs_abi")
            self.log(
                f"[+] Fix applied: patched {path_hide.name} for SuSFS ABI "
                f"(fuse_fn={has_fuse_fn}, inode_1arg={has_inode_1arg})"
            )

    def apply_vendor_fragment_fixes(self, frag_path: Path | None) -> None:
        if not (self.cfg.strip_vendor_localversion and frag_path and frag_path.exists()):
            return
        lines = frag_path.read_text(encoding="utf-8").splitlines(keepends=True)
        cleaned = [ln for ln in lines if "CONFIG_LOCALVERSION" not in ln]
        if len(cleaned) != len(lines):
            frag_path.write_text("".join(cleaned), encoding="utf-8")
            self.applied.append("strip_vendor_localversion")
            self.log(f"[+] Fix applied: stripped CONFIG_LOCALVERSION from {frag_path.name}")

    def _apply_patch_dir(self, patch_dir: Path, target_dir: Path, label: str) -> None:
        if not (patch_dir.is_dir() and target_dir.is_dir()):
            return
        for patch_file in sorted(patch_dir.glob("*.patch")):
            self.log(f"[*] Applying custom {label} patch: {patch_file.name}")
            with patch_file.open("rb") as pfh:
                res = subprocess.run(
                    ["patch", "-p1", "--forward", "--fuzz=3"],
                    cwd=str(target_dir),
                    stdin=pfh,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                )
            if res.stdout.strip():
                self.log(res.stdout.rstrip())
            if res.returncode != 0:
                raise FixError(f"Custom patch failed ({label}/{patch_file.name}, exit {res.returncode})")
            self.applied.append(f"{label}/{patch_file.name}")

    def apply_custom_patches(
        self,
        kroot: Path,
        finasu_dest: Path | None,
        nomount_dest: Path | None,
    ) -> None:
        base = self.repo_root / self.cfg.patches_dir
        if not base.is_dir():
            return
        self._apply_patch_dir(base / "kernel", kroot, "kernel")
        if finasu_dest:
            self._apply_patch_dir(base / "finasu", finasu_dest, "finasu")
        if nomount_dest:
            self._apply_patch_dir(base / "nomount", nomount_dest, "nomount")
