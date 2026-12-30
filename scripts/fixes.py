from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class FixError(RuntimeError):
    pass


@dataclass(frozen=True)
class FixesConfig:
    patches_dir: str = "patches"
    strip_gki_protected_exports: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FixesConfig:
        return cls(
            patches_dir=str(data.get("patches_dir", "patches")),
            strip_gki_protected_exports=bool(data.get("strip_gki_protected_exports", True)),
        )


class FixManager:
    def __init__(self, cfg: FixesConfig, repo_root: Path, log_fn: Callable[[str], None]) -> None:
        self.cfg = cfg
        self.repo_root = repo_root
        self.log = log_fn
        self.applied: list[str] = []

    def apply_susfs_fixes(self, kroot: Path) -> None:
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
