from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from fixes import FixError, FixesConfig, FixManager


@dataclass(frozen=True)
class ToolchainConfig:
    llvm_major: str
    llvm_repo_base: str
    llvm_key_url: str
    aosp_revision: str
    aosp_repo: str
    aosp_branch: str
    antman_url: str
    custom_url: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolchainConfig:
        return cls(
            llvm_major=str(data.get("llvm_major", "auto")).strip().lower(),
            llvm_repo_base=str(data["llvm_repo_base"]).rstrip("/"),
            llvm_key_url=str(data["llvm_key_url"]),
            aosp_revision=str(data.get("aosp_revision", "auto")).strip(),
            aosp_repo=str(data["aosp_repo"]).rstrip("/"),
            aosp_branch=str(data.get("aosp_branch", "main-kernel")).strip(),
            antman_url=str(data["antman_url"]),
            custom_url=str(data.get("custom_url", "")),
        )


@dataclass(frozen=True)
class ProjectConfig:
    kernel_name: str
    kernel_version: str
    android_release: str
    timezone: str
    kernel_repo: str
    kernel_branch: str
    kernel_defconfig: str
    vendor_fragment: str
    build_user: str
    build_host: str
    toolchains: ToolchainConfig
    anykernel_repo: str
    susfs_repo: str
    susfs_branches: tuple[str, str]
    finasu_repo: str
    finasu_branches: tuple[str, str]
    nomount_repo: str
    nomount_branches: tuple[str, str]
    pahole_repo: str
    ksu_expected_size2: str
    ksu_expected_hash2: str
    fixes: FixesConfig
    cmdline_extra: tuple[str, ...]
    enable_configs: tuple[str, ...]
    disable_configs: tuple[str, ...]
    required_configs: tuple[str, ...]

    @classmethod
    def from_toml(cls, path: Path) -> ProjectConfig:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        k = raw["kernel"]
        s = raw["sources"]
        ksu = raw["ksu"]
        t = raw["tuning"]
        return cls(
            kernel_name=k["name"],
            kernel_version=k["version"],
            android_release=k["android_release"],
            timezone=k["timezone"],
            kernel_repo=k["repo"],
            kernel_branch=k["branch"],
            kernel_defconfig=k["defconfig"],
            vendor_fragment=k.get("vendor_fragment", ""),
            build_user=k.get("build_user", "builder"),
            build_host=k.get("build_host", "github-actions"),
            toolchains=ToolchainConfig.from_dict(raw["toolchains"]),
            anykernel_repo=s["anykernel_repo"],
            susfs_repo=s["susfs_repo"],
            susfs_branches=(s["susfs_branches"][0], s["susfs_branches"][1]),
            finasu_repo=s["finasu_repo"],
            finasu_branches=(s["finasu_branches"][0], s["finasu_branches"][1]),
            nomount_repo=s["nomount_repo"],
            nomount_branches=(s["nomount_branches"][0], s["nomount_branches"][1]),
            pahole_repo=s["pahole_repo"],
            ksu_expected_size2=ksu["expected_size2"],
            ksu_expected_hash2=ksu["expected_hash2"],
            fixes=FixesConfig.from_dict(raw.get("fixes", {})),
            cmdline_extra=tuple(t.get("cmdline_extra", ())),
            enable_configs=tuple(t.get("enable_configs", ())),
            disable_configs=tuple(t.get("disable_configs", ())),
            required_configs=tuple(t.get("required_configs", ())),
        )

    @property
    def kernel_repo_slug(self) -> str:
        return self.kernel_repo.removeprefix("https://github.com/").removesuffix(".git")


@dataclass
class BuildOptions:
    variant_name: str
    ksu_mode: str
    susfs: bool
    version: str
    toolchain: str
    custom_toolchain_url: str
    dry_run: bool
    lto: str
    ksu_hook: str
    nomount: bool

    @property
    def effective_lto(self) -> str:
        return self.lto

    @property
    def needs_full_compile(self) -> bool:
        return not self.dry_run

    @property
    def variant_label(self) -> str:
        parts = ["FinaSU"]
        if self.susfs:
            parts.append("SuSFS")
            if self.ksu_hook == "susfs_inline":
                parts.append("Inline")
        if self.nomount:
            parts.append("NoMount")
        return "+".join(parts)

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]+", "-", self.variant_label).strip("-").lower()


@dataclass
class BuildState:
    status: str = "running"
    failure_reason: str = ""
    linux_version: str = "N/A"
    toolchain_id: str = ""
    compiler_string: str = "N/A"
    pahole_version: str = "N/A"
    compile_time: str = "Skipped"
    finasu_branch: str = ""
    finasu_ver: str = ""
    susfs_branch: str = ""
    susfs_version: str = ""
    nomount_branch: str = ""
    ksu_syms: int = 0
    susfs_syms: int = 0
    nm_syms: int = 0
    applied_fixes: list[str] = field(default_factory=list)
    timings: dict[str, str] = field(default_factory=dict)
    changelogs: dict[str, str] = field(default_factory=dict)
    produced_files: list[dict[str, str]] = field(default_factory=list)


class BuildError(RuntimeError):
    pass


def str_to_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def fmt_duration(seconds: float) -> str:
    sec = int(seconds)
    return f"{sec // 60}m {sec % 60}s" if sec >= 60 else f"{sec}s"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def human_size(path: Path) -> str:
    size = float(path.stat().st_size)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0:
            return f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}TB"


def total_ram_gb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / (1024 * 1024)
    except Exception:
        pass
    return 16.0


def append_github_output(key: str, value: str) -> None:
    if out := os.environ.get("GITHUB_OUTPUT"):
        with Path(out).open("a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def append_github_summary(markdown: str) -> None:
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")


class CommandRunner:
    def __init__(self, log_file: Path) -> None:
        self.log_file = log_file
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self.env = os.environ.copy()
        self.env.setdefault("DEBIAN_FRONTEND", "noninteractive")
        self.env.setdefault("GIT_TERMINAL_PROMPT", "0")
        self._lock = threading.Lock()

    def log(self, message: str) -> None:
        with self._lock:
            print(message, flush=True)
            with self.log_file.open("a", encoding="utf-8") as fh:
                fh.write(message + "\n")

    @contextlib.contextmanager
    def group(self, title: str, timings: dict[str, str] | None = None, key: str | None = None) -> Iterator[None]:
        t0 = time.monotonic()
        print(f"::group::{title}", flush=True)
        with self._lock:
            with self.log_file.open("a", encoding="utf-8") as fh:
                fh.write(f"\n===== {title} =====\n")
        try:
            yield
        finally:
            if timings is not None and key:
                timings[key] = fmt_duration(time.monotonic() - t0)
            print("::endgroup::", flush=True)

    def run(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        check: bool = True,
        retries: int = 1,
        retry_delay: int = 4,
        quiet: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        run_env = self.env.copy()
        if extra_env:
            run_env.update(extra_env)

        last_rc = 0
        last_out = ""
        for attempt in range(1, retries + 1):
            if not quiet:
                self.log(f"$ {' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd else None,
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
            )
            chunks: list[str] = []
            assert proc.stdout is not None
            for line in proc.stdout:
                chunks.append(line)
                if not quiet:
                    with self._lock:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                        with self.log_file.open("a", encoding="utf-8") as fh:
                            fh.write(line)
            proc.wait()
            last_rc = proc.returncode
            last_out = "".join(chunks)
            if last_rc == 0:
                return subprocess.CompletedProcess(cmd, last_rc, last_out, "")
            if attempt < retries:
                self.log(f"[!] Failed (attempt {attempt}/{retries}, rc={last_rc}), retrying in {retry_delay}s...")
                time.sleep(retry_delay)

        if check:
            raise BuildError(f"Command failed (exit {last_rc}): {' '.join(cmd)}")
        return subprocess.CompletedProcess(cmd, last_rc, last_out, "")

    def capture(self, cmd: list[str], cwd: Path | None = None, check: bool = True) -> str:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=self.env,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if check and res.returncode != 0:
            raise BuildError(f"Command failed (exit {res.returncode}): {' '.join(cmd)}\n{res.stderr.strip()}")
        return res.stdout.strip()


class TelemetryMonitor:
    def __init__(self, telemetry_file: Path, interval: int = 45) -> None:
        self.telemetry_file = telemetry_file
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _snapshot(self) -> str:
        ts = time.strftime("%H:%M:%S")
        mem_lines = subprocess.run(["free", "-m"], capture_output=True, text=True).stdout.splitlines()
        ram, swap = "N/A", "N/A"
        for ln in mem_lines:
            parts = ln.split()
            if parts and parts[0] == "Mem:":
                ram = f"{parts[2]}/{parts[1]}MB"
            elif parts and parts[0] == "Swap:":
                swap = f"{parts[2]}/{parts[1]}MB"

        disk_free_gb = shutil.disk_usage("/").free / (1024 ** 3)
        ps_lines = subprocess.run(["ps", "-eo", "comm,rss", "--sort=-rss"], capture_output=True, text=True).stdout.splitlines()
        top_proc = "N/A"
        if len(ps_lines) > 1:
            tp = ps_lines[1].split()
            if len(tp) >= 2 and tp[1].isdigit():
                top_proc = f"{tp[0]}({int(tp[1]) // 1024}MB)"
        return f"[{ts}] RAM:{ram} | Swap:{swap} | DiskFree:{disk_free_gb:.1f}GB | Top:{top_proc}"

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                with self.telemetry_file.open("a", encoding="utf-8") as fh:
                    fh.write(self._snapshot() + "\n")
            except Exception:
                pass
            self._stop.wait(self.interval)


class LogAnalyzer:
    ERROR_RE = re.compile(
        r"("
        r"\berror:|"
        r"\bfatal error:|"
        r"\bld\.lld:\s*error|"
        r"undefined (?:reference|symbol)|"
        r"make(?:\[\d+\])?:\s*\*\*\*|"
        r"Hunk #\d+ FAILED|"
        r"No space left on device|"
        r"killed|signal 9|out of memory|cannot allocate memory|"
        r"lost communication|"
        r"pahole:|BTF:.*failed|FAILED:\s*load BTF|"
        r"^::error::"
        r")",
        re.IGNORECASE,
    )

    @classmethod
    def extract_blocks(cls, lines: list[str], before: int = 2, after: int = 3) -> list[str]:
        blocks: list[str] = []
        seen: set[tuple[int, str]] = set()
        for idx, line in enumerate(lines):
            if cls.ERROR_RE.search(line):
                start = max(0, idx - before)
                end = min(len(lines), idx + after + 1)
                key = (start, line.strip())
                if key not in seen:
                    seen.add(key)
                    blocks.append("\n".join(f"{i + 1}: {lines[i]}" for i in range(start, end)))
        return blocks

    @staticmethod
    def collect_oom_events() -> list[str]:
        try:
            res = subprocess.run(["sudo", "dmesg", "-T"], capture_output=True, text=True, timeout=10)
            return [
                ln for ln in res.stdout.splitlines()
                if re.search(r"oom|killed process|out of memory|page allocation failure", ln, re.IGNORECASE)
            ]
        except Exception:
            return []

    @classmethod
    def write_report(
        cls,
        title: str,
        log_file: Path,
        report_md: Path,
        errors_txt: Path | None = None,
        telemetry_file: Path | None = None,
        search_rej_root: Path | None = None,
        check_dmesg: bool = False,
    ) -> dict[str, Any]:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines() if log_file.exists() else []
        blocks = cls.extract_blocks(lines)
        oom_lines = cls.collect_oom_events() if check_dmesg else []
        rej_files = sorted(search_rej_root.rglob("*.rej")) if search_rej_root and search_rej_root.exists() else []
        telemetry = (
            telemetry_file.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
            if telemetry_file and telemetry_file.exists()
            else []
        )

        if errors_txt:
            errors_txt.write_text(
                "\n\n---\n\n".join(blocks[:150]) or "No explicit error lines matched.",
                encoding="utf-8",
            )

        md: list[str] = [
            f"# Error & Crash Report (`{title}`)\n",
            f"- **Matched Error Blocks:** {len(blocks)}",
            f"- **Kernel OOM Events (`dmesg`):** {len(oom_lines)}",
            f"- **Rejected Patch Files (`*.rej`):** {len(rej_files)}\n",
        ]
        if oom_lines:
            md.append("## Kernel OOM / Memory Kill Events\n```text\n" + "\n".join(oom_lines[-20:]) + "\n```\n")
        if rej_files:
            md.append("## Rejected Patch Hunks\n")
            for rf in rej_files[:10]:
                snippet = rf.read_text(encoding="utf-8", errors="replace")[:1500]
                md.append(f"### `{rf}`\n```diff\n{snippet}\n```\n")
        if blocks:
            md.append("## Extracted Errors (First 40)\n```text\n" + "\n\n---\n\n".join(blocks[:40]) + "\n```\n")
        if telemetry:
            md.append("## Last 15 Resource Telemetry Readings\n```text\n" + "\n".join(telemetry) + "\n```\n")
        if lines:
            md.append("## Last 60 Lines of Log\n```text\n" + "\n".join(lines[-60:]) + "\n```\n")

        report_md.write_text("\n".join(md), encoding="utf-8")
        return {
            "error_count": len(blocks),
            "oom_lines": oom_lines,
            "rej_files": rej_files,
            "top_blocks": blocks[:10],
        }


class KernelBuilder:
    def __init__(self, cfg: ProjectConfig, opts: BuildOptions) -> None:
        self.cfg = cfg
        self.opts = opts
        self.state = BuildState(toolchain_id=opts.toolchain)

        self.workdir = Path.cwd()
        self.artifacts_dir = self.workdir / "artifacts"
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.work = self.workdir / "_work"
        self.work.mkdir(parents=True, exist_ok=True)

        self.ksrc = self.work / "ksrc"
        self.outdir = self.work / "out"
        self.susfs_dir = self.work / "susfs"
        self.finasu_stage = self.work / "FinaSU"
        self.nomount_dir = self.work / "nomount"
        self.toolchain_dir = self.work / "toolchain"
        self.toolchain_bin: Path | None = None
        self.pahole_prefix = Path.home() / ".local"
        self.ak_dir = self.work / "anykernel"
        self.ak_tools = self.work / "anykernel-arm64"

        self.log_file = self.artifacts_dir / f"build-{self.opts.slug}.log"
        self.telemetry_file = self.artifacts_dir / f"telemetry-{self.opts.slug}.log"
        self.runner = CommandRunner(self.log_file)
        self.fix_mgr = FixManager(self.cfg.fixes, self.workdir, self.runner.log)

    def _handle_sigterm(self, signum: int, _frame: Any) -> None:
        raise BuildError(f"Terminated by signal {signum}")

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._handle_sigterm)
        pipeline_t0 = time.monotonic()
        try:
            if self.opts.toolchain == "custom-url" and not (
                self.opts.custom_toolchain_url or self.cfg.toolchains.custom_url
            ):
                raise BuildError("custom-url selected but no custom_toolchain_url provided.")

            self.install_dependencies()
            self.resolve_branches()
            self.parallel_fetch_and_setup()
            self.activate_toolchain()
            self.integrate_features()
            self.configure_defconfig()

            if self.opts.dry_run:
                dummy = self.artifacts_dir / f"test-{self.opts.slug}.zip"
                dummy.write_text(f"dry-run-{self.opts.variant_label}\n", encoding="utf-8")
                self.state.status = "dry-run-ok"
                self.runner.log("[+] Dry-run completed successfully.")
                return

            self.optimize_swap_and_memory()
            self.compile_kernel()
            self.verify_symbols()
            self.package_anykernel()
            self.state.status = "success"
        except Exception as exc:
            self.state.status = "failed"
            self.state.failure_reason = str(exc)
            self.runner.log(f"[-] Pipeline failed: {exc}")
            raise
        finally:
            self.state.applied_fixes = list(self.fix_mgr.applied)
            self.state.timings["Total"] = fmt_duration(time.monotonic() - pipeline_t0)
            self.finalize_outputs()

    def install_dependencies(self) -> None:
        with self.runner.group("Install Build Dependencies", self.state.timings, "Dependencies"):
            subprocess.run(["sudo", "timedatectl", "set-timezone", self.cfg.timezone], check=False)
            self.runner.env["TZ"] = self.cfg.timezone
            self.runner.run(["sudo", "apt-get", "update", "-qq"])
            self.runner.run(["sudo", "apt-get", "remove", "-y", "--purge", "dwarves", "pahole"], check=False, quiet=True)
            self.runner.run([
                "sudo", "apt-get", "install", "-y", "-qq",
                "libdw-dev", "gh", "bc", "bison", "flex", "libssl-dev",
                "libelf-dev", "cmake", "zlib1g-dev", "cpio",
                "python3", "gawk", "wget", "curl", "patch",
                "ca-certificates", "xz-utils", "zstd",
            ])

    def _resolve_branch(self, repo: str, preferred: str, fallback: str) -> str:
        res = subprocess.run(
            ["git", "ls-remote", "--exit-code", "--heads", repo, preferred],
            env=self.runner.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return preferred if res.returncode == 0 else fallback

    def resolve_branches(self) -> None:
        with self.runner.group("Resolve Upstream Branches"):
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                f_finasu = pool.submit(self._resolve_branch, self.cfg.finasu_repo, *self.cfg.finasu_branches)
                f_susfs = pool.submit(self._resolve_branch, self.cfg.susfs_repo, *self.cfg.susfs_branches)
                f_nomount = pool.submit(self._resolve_branch, self.cfg.nomount_repo, *self.cfg.nomount_branches)
                self.state.finasu_branch = f_finasu.result()
                self.state.susfs_branch = f_susfs.result()
                self.state.nomount_branch = f_nomount.result()

            self.runner.log(
                f"[*] Branches -> FinaSU: {self.state.finasu_branch} | "
                f"SuSFS: {self.state.susfs_branch} | NoMount: {self.state.nomount_branch}"
            )

    def _gh_latest_commit(self, repo_slug: str, branch: str) -> str:
        try:
            out = self.runner.capture([
                "gh", "api", f"repos/{repo_slug}/commits?sha={branch}&per_page=1",
                "--jq",
                '.[] | "- [" + .sha[0:7] + "](" + .html_url + ") " + (.commit.message | split("\\n")[0])',
            ])
            return out or "*No changelog available*"
        except Exception:
            return f"*Failed to fetch changelog for `{repo_slug}@{branch}`*"

    @staticmethod
    def _find_clang_bin(root: Path) -> Path:
        direct = root / "bin" / "clang"
        if direct.exists():
            return direct.parent
        for cand in sorted(root.rglob("clang")):
            if cand.parent.name == "bin" and (cand.is_file() or cand.is_symlink()):
                return cand.parent
        raise BuildError(f"Could not locate bin/clang inside {root}")

    @staticmethod
    def _ubuntu_codename() -> str:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
        m = re.search(r'^VERSION_CODENAME="?([a-z0-9_-]+)"?$', text, re.M)
        if not m:
            raise BuildError("Could not detect VERSION_CODENAME from /etc/os-release")
        return m.group(1)

    def _setup_llvm_dev(self) -> Path:
        codename = self._ubuntu_codename()
        pinned = self.cfg.toolchains.llvm_major
        suite = f"llvm-toolchain-{codename}" if pinned == "auto" else f"llvm-toolchain-{codename}-{pinned}"
        key_path = "/etc/apt/keyrings/apt.llvm.org.asc"

        self.runner.log(f"[*] Configuring apt.llvm.org ({suite})...")
        self.runner.run(["sudo", "mkdir", "-p", "/etc/apt/keyrings"], quiet=True)
        self.runner.run(
            ["sudo", "curl", "-fsSL", self.cfg.toolchains.llvm_key_url, "-o", key_path],
            retries=3,
            quiet=True,
        )

        sources_entry = (
            f"Types: deb\n"
            f"URIs: {self.cfg.toolchains.llvm_repo_base}/{codename}/\n"
            f"Suites: {suite}\n"
            f"Components: main\n"
            f"Signed-By: {key_path}\n"
        )
        subprocess.run(
            ["sudo", "tee", "/etc/apt/sources.list.d/llvm-dev.sources"],
            input=sources_entry,
            text=True,
            stdout=subprocess.DEVNULL,
            check=True,
        )
        self.runner.run(["sudo", "-E", "apt-get", "update", "-qq"], retries=3, quiet=True)

        if pinned == "auto":
            out = self.runner.capture(["apt-cache", "search", "--names-only", r"^clang-[0-9]+$"])
            versions = [int(m.group(1)) for m in re.finditer(r"^clang-(\d+)\b", out, re.M)]
            if not versions:
                raise BuildError("Could not auto-detect LLVM nightly major version")
            ver = str(max(versions))
        else:
            ver = pinned

        self.runner.log(f"[*] Installing LLVM {ver} Nightly (clang-{ver}, lld-{ver}, llvm-{ver})...")
        self.runner.run(
            ["sudo", "-E", "apt-get", "install", "-y", "-qq", f"clang-{ver}", f"lld-{ver}", f"llvm-{ver}"],
            retries=2,
            quiet=True,
        )
        bin_dir = Path(f"/usr/lib/llvm-{ver}/bin")
        if not (bin_dir / "clang").exists():
            raise BuildError(f"LLVM {ver} clang missing at {bin_dir}")
        self.runner.log(f"[+] LLVM {ver} Nightly ready.")
        return bin_dir

    def _setup_neutron_clang(self) -> Path:
        self.runner.log("[*] Downloading fresh Neutron Clang via antman...")
        self.toolchain_dir.mkdir(parents=True, exist_ok=True)
        antman = self.toolchain_dir / "antman"
        urllib.request.urlretrieve(self.cfg.toolchains.antman_url, antman)
        antman.chmod(antman.stat().st_mode | stat.S_IXUSR)
        self.runner.run(["./antman", "-S"], cwd=self.toolchain_dir, retries=4, quiet=True)

        clang_bin = self.toolchain_dir / "bin" / "clang"
        if subprocess.run([str(clang_bin), "-v"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            self.runner.log("[*] Applying Neutron Clang glibc patch...")
            self.runner.run(["./antman", "--patch=glibc"], cwd=self.toolchain_dir, retries=3, quiet=True)
        if not clang_bin.exists():
            raise BuildError(f"Neutron Clang binary missing at {clang_bin}")
        self.runner.log("[+] Neutron Clang ready.")
        return clang_bin.parent

    def _setup_archive_toolchain(self, url: str, label: str) -> Path:
        self.runner.log(f"[*] Downloading {label} toolchain...")
        self.toolchain_dir.mkdir(parents=True, exist_ok=True)
        url_path = urllib.parse.urlparse(url).path.lower()
        archive = self.work / "toolchain-archive"
        self.runner.run(["curl", "-fsSL", url, "-o", str(archive)], retries=3, quiet=True)

        if url_path.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(self.toolchain_dir)
        elif url_path.endswith((".zst", ".tzst")):
            self.runner.run(["tar", "--zstd", "-xf", str(archive), "-C", str(self.toolchain_dir)], quiet=True)
        else:
            self.runner.run(["tar", "-xf", str(archive), "-C", str(self.toolchain_dir)], quiet=True)

        archive.unlink(missing_ok=True)
        bin_dir = self._find_clang_bin(self.toolchain_dir)
        for item in bin_dir.iterdir():
            if item.is_file():
                item.chmod(item.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.runner.log(f"[+] {label} toolchain ready.")
        return bin_dir

    def _resolve_aosp_revision(self) -> str:
        pinned = self.cfg.toolchains.aosp_revision
        if pinned.lower() != "auto":
            return pinned
        tree_url = f"{self.cfg.toolchains.aosp_repo}/+/refs/heads/{self.cfg.toolchains.aosp_branch}/?format=JSON"
        res = self.runner.run(["curl", "-fsSL", tree_url], retries=3, quiet=True)
        payload = res.stdout.lstrip()
        if payload.startswith(")]}'"):
            payload = payload.split("\n", 1)[1]
        data = json.loads(payload)
        revs: list[tuple[int, str, str]] = []
        for entry in data.get("entries", []):
            if entry.get("type") != "tree":
                continue
            name = str(entry.get("name", ""))
            if m := re.fullmatch(r"clang-r(\d+)([a-z]*)", name):
                revs.append((int(m.group(1)), m.group(2), name))
        if not revs:
            raise BuildError("Could not auto-detect latest AOSP clang-r revision")
        revs.sort(key=lambda item: (item[0], item[1]))
        return revs[-1][2]

    def _setup_aosp_dev(self) -> Path:
        rev = self._resolve_aosp_revision()
        url = f"{self.cfg.toolchains.aosp_repo}/+archive/refs/heads/{self.cfg.toolchains.aosp_branch}/{rev}.tar.gz"
        self.runner.log(f"[*] Resolved AOSP Clang revision: {rev}")
        return self._setup_archive_toolchain(url, f"AOSP Clang Dev ({rev})")

    def _setup_toolchain(self) -> Path:
        tc = self.opts.toolchain
        if tc == "llvm-dev":
            return self._setup_llvm_dev()
        if tc == "aosp-dev":
            return self._setup_aosp_dev()
        if tc == "neutron":
            return self._setup_neutron_clang()
        if tc == "custom-url":
            url = self.opts.custom_toolchain_url or self.cfg.toolchains.custom_url
            return self._setup_archive_toolchain(url, "Custom")
        raise BuildError(f"Unknown toolchain: {tc}")

    def _build_pahole(self) -> None:
        self.runner.log("[*] Building fresh pahole from source...")
        pahole_src = self.work / "pahole-src"
        self.runner.run([
            "git", "clone", "-q", "--depth=1", "--recurse-submodules", "--shallow-submodules",
            self.cfg.pahole_repo, str(pahole_src),
        ], retries=3, quiet=True)
        build_dir = pahole_src / "build"
        build_dir.mkdir(parents=True, exist_ok=True)
        lib_dir = self.pahole_prefix / "lib"
        self.runner.run([
            "cmake",
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DCMAKE_INSTALL_PREFIX={self.pahole_prefix}",
            f"-DCMAKE_INSTALL_RPATH={lib_dir}",
            "-DCMAKE_BUILD_WITH_INSTALL_RPATH=ON",
            "-D__LIB=lib",
            "..",
        ], cwd=build_dir, quiet=True)
        self.runner.run(["make", f"-j{os.cpu_count() or 2}"], cwd=build_dir, quiet=True)
        self.runner.run(["make", "install"], cwd=build_dir, quiet=True)
        shutil.rmtree(pahole_src, ignore_errors=True)
        self.runner.log("[+] pahole built and installed.")

    def _clone_repo(
        self,
        url: str,
        dest: Path,
        branch: str | None = None,
        shallow: bool = True,
        treeless: bool = False,
    ) -> None:
        cmd = ["git", "clone", "-q"]
        if shallow:
            cmd.append("--depth=1")
        elif treeless:
            cmd.append("--filter=blob:none")
        if branch:
            cmd.extend(["-b", branch])
        cmd.extend([url, str(dest)])
        self.runner.run(cmd, retries=3, quiet=True)

    def parallel_fetch_and_setup(self) -> None:
        with self.runner.group("Parallel Fetch & Fresh Toolchain Build", self.state.timings, "Fetch & Toolchain"):
            tasks: dict[str, concurrent.futures.Future[Any]] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                tasks["ksrc"] = pool.submit(self._clone_repo, self.cfg.kernel_repo, self.ksrc, self.cfg.kernel_branch, True)
                tasks["susfs"] = pool.submit(self._clone_repo, self.cfg.susfs_repo, self.susfs_dir, self.state.susfs_branch, True)
                tasks["toolchain"] = pool.submit(self._setup_toolchain)
                tasks["pahole"] = pool.submit(self._build_pahole)

                if self.opts.ksu_mode == "ksu":
                    tasks["finasu"] = pool.submit(
                        self._clone_repo, self.cfg.finasu_repo, self.finasu_stage, self.state.finasu_branch, False, True
                    )
                if self.opts.nomount:
                    tasks["nomount"] = pool.submit(
                        self._clone_repo, self.cfg.nomount_repo, self.nomount_dir, self.state.nomount_branch, True
                    )

                if self.opts.needs_full_compile:
                    tasks["ak3"] = pool.submit(self._clone_repo, self.cfg.anykernel_repo, self.ak_dir, None, True)
                    tasks["ak3_tools"] = pool.submit(self._clone_repo, self.cfg.anykernel_repo, self.ak_tools, "arm64-tools", True)

                finasu_slug = self.cfg.finasu_repo.removeprefix("https://github.com/").removesuffix(".git")
                nomount_slug = self.cfg.nomount_repo.removeprefix("https://github.com/").removesuffix(".git")
                tasks["log_kernel"] = pool.submit(self._gh_latest_commit, self.cfg.kernel_repo_slug, self.cfg.kernel_branch)
                tasks["log_finasu"] = pool.submit(self._gh_latest_commit, finasu_slug, self.state.finasu_branch)
                tasks["log_nomount"] = pool.submit(self._gh_latest_commit, nomount_slug, self.state.nomount_branch)

                for fut in tasks.values():
                    fut.result()

            self.toolchain_bin = tasks["toolchain"].result()

            susfs_base = self.cfg.susfs_repo.removeprefix("https://")
            susfs_log = self.runner.capture([
                "git", "log", f"--pretty=format:- [%h](https://{susfs_base}/commit/%H) %s", "-1"
            ], cwd=self.susfs_dir)

            self.state.changelogs = {
                "kernel": tasks["log_kernel"].result(),
                "finasu": tasks["log_finasu"].result(),
                "susfs": susfs_log or "*No changelog available*",
                "nomount": tasks["log_nomount"].result(),
            }

            kver = self.runner.capture(["make", "-s", "--no-print-directory", "-C", str(self.ksrc), "kernelversion"])
            self.state.linux_version = kver.splitlines()[-1].strip()
            self.runner.log(f"[+] Kernel source ready (Linux {self.state.linux_version})")

    def activate_toolchain(self) -> None:
        if not self.toolchain_bin:
            raise BuildError("Toolchain bin directory not initialized.")
        clang_bin = self.toolchain_bin
        pahole_bin = self.pahole_prefix / "bin"
        pahole_lib = self.pahole_prefix / "lib"

        existing_ld = self.runner.env.get("LD_LIBRARY_PATH", "")
        self.runner.env["PATH"] = f"{clang_bin}:{pahole_bin}:{self.runner.env['PATH']}"
        self.runner.env["LD_LIBRARY_PATH"] = f"{pahole_lib}:{existing_ld}" if existing_ld else str(pahole_lib)

        clang_v = subprocess.run([str(clang_bin / "clang"), "-v"], capture_output=True, text=True).stderr
        first_line = clang_v.splitlines()[0] if clang_v else "Clang"
        self.state.compiler_string = re.sub(r"\(https?://.*", "", first_line).replace(" version", "").strip()
        self.state.pahole_version = self.runner.capture([str(pahole_bin / "pahole"), "--version"]).splitlines()[0]
        self.runner.log(
            f"[+] Active Toolchain [{self.opts.toolchain}]: {self.state.compiler_string} | pahole {self.state.pahole_version}"
        )

    def _kroot(self) -> Path:
        return self.ksrc / "common" if (self.ksrc / "common" / "fs").is_dir() else self.ksrc

    @staticmethod
    def _insert_kconfig_source(kconfig_path: Path, source_line: str) -> None:
        if not kconfig_path.exists():
            raise BuildError(f"Missing Kconfig file: {kconfig_path}")
        lines = [ln for ln in kconfig_path.read_text(encoding="utf-8").splitlines(keepends=True) if ln.strip() != source_line]
        last_endmenu = max((i for i, ln in enumerate(lines) if ln.strip() == "endmenu"), default=-1)
        entry = source_line + "\n"
        if last_endmenu != -1:
            lines.insert(last_endmenu, entry)
        else:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            lines.append(entry)
        kconfig_path.write_text("".join(lines), encoding="utf-8")

    @staticmethod
    def _append_unique_line(file_path: Path, marker: str, line_to_add: str) -> None:
        content = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
        if marker not in content:
            sep = "" if (not content or content.endswith("\n")) else "\n"
            file_path.write_text(f"{content}{sep}\n{line_to_add}\n", encoding="utf-8")

    def integrate_features(self) -> None:
        with self.runner.group("Integrate FinaSU, SuSFS, NoMount & Fixes", self.state.timings, "Patching"):
            kroot = self._kroot()
            finasu_dest: Path | None = None
            nomount_dest: Path | None = None

            if self.opts.ksu_mode == "ksu":
                driver_dir = kroot / "drivers"
                symlink_target = "../../FinaSU/kernel" if kroot != self.ksrc else "../FinaSU/kernel"
                finasu_dest = self.ksrc / "FinaSU"

                for target in (self.ksrc / "KernelSU", finasu_dest, driver_dir / "kernelsu"):
                    if target.is_symlink() or target.is_file():
                        target.unlink()
                    elif target.is_dir():
                        shutil.rmtree(target)

                for fname in ("Makefile", "Kconfig"):
                    fpath = driver_dir / fname
                    if fpath.exists():
                        cleaned = [ln for ln in fpath.read_text(encoding="utf-8").splitlines(keepends=True) if "kernelsu" not in ln]
                        fpath.write_text("".join(cleaned), encoding="utf-8")

                shutil.move(str(self.finasu_stage), str(finasu_dest))
                (driver_dir / "kernelsu").symlink_to(symlink_target)
                self._append_unique_line(driver_dir / "Makefile", "kernelsu/", "obj-$(CONFIG_KSU) += kernelsu/")
                self._insert_kconfig_source(driver_dir / "Kconfig", 'source "drivers/kernelsu/Kconfig"')

                try:
                    self.state.finasu_ver = self.runner.capture(["git", "describe", "--tags", "--always"], cwd=finasu_dest)
                except BuildError:
                    self.state.finasu_ver = self.runner.capture(["git", "rev-parse", "--short", "HEAD"], cwd=finasu_dest)
                self.runner.log(f"[+] FinaSU integrated ({self.state.finasu_ver} @ {self.state.finasu_branch})")

                if self.opts.susfs:
                    patches_dir = self.susfs_dir / "kernel_patches"
                    patch_candidates = sorted(patches_dir.glob("50_add_susfs_in_*.patch"))
                    if not patch_candidates:
                        raise BuildError(f"SuSFS patch not found in {patches_dir}")
                    patch_file = patch_candidates[0]

                    shutil.copytree(patches_dir / "fs", kroot / "fs", dirs_exist_ok=True)
                    shutil.copytree(patches_dir / "include" / "linux", kroot / "include" / "linux", dirs_exist_ok=True)

                    self.runner.log(f"[*] Applying SuSFS patch ({patch_file.name})...")
                    with patch_file.open("rb") as pfh:
                        res = subprocess.run(
                            ["patch", "-p1", "--forward", "--fuzz=3"],
                            cwd=str(kroot),
                            stdin=pfh,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            errors="replace",
                        )
                        self.runner.log(res.stdout.rstrip())
                        if res.returncode != 0:
                            raise BuildError(f"SuSFS patch failed (exit {res.returncode})")

                    susfs_h = kroot / "include" / "linux" / "susfs.h"
                    if susfs_h.exists():
                        m = re.search(r'^#define\s+SUSFS_VERSION\s+"([^"]+)"', susfs_h.read_text(encoding="utf-8"), re.M)
                        self.state.susfs_version = m.group(1) if m else "unknown"
                    self.runner.log(f"[+] SuSFS integrated (version: {self.state.susfs_version})")

                    self.fix_mgr.apply_susfs_fixes(kroot, finasu_dest)

            if self.opts.nomount:
                nomount_dest = kroot / "fs" / "nomount"
                shutil.rmtree(nomount_dest, ignore_errors=True)
                fs_makefile = kroot / "fs" / "Makefile"
                if fs_makefile.exists():
                    cleaned = [ln for ln in fs_makefile.read_text(encoding="utf-8").splitlines(keepends=True) if "CONFIG_NOMOUNT" not in ln]
                    fs_makefile.write_text("".join(cleaned), encoding="utf-8")

                shutil.copytree(self.nomount_dir / "kernel" / "src", nomount_dest, dirs_exist_ok=True)
                self._insert_kconfig_source(kroot / "fs" / "Kconfig", 'source "fs/nomount/Kconfig"')
                self._append_unique_line(fs_makefile, "CONFIG_NOMOUNT", "obj-$(CONFIG_NOMOUNT) += nomount/")
                self.runner.log(f"[+] NoMount integrated ({self.state.nomount_branch})")

            self.fix_mgr.apply_custom_patches(kroot, finasu_dest, nomount_dest)

    def _base_make_args(self, jobs: int) -> list[str]:
        return [
            "LLVM=1",
            "LLVM_IAS=1",
            "ARCH=arm64",
            "CROSS_COMPILE=aarch64-linux-gnu-",
            "CROSS_COMPILE_COMPAT=arm-linux-gnueabi-",
            "HOSTCFLAGS=-Wno-error -Wno-incompatible-pointer-types-discards-qualifiers",
            "EXTRA_CFLAGS=-Wno-error -Wno-incompatible-pointer-types-discards-qualifiers",
            f"-j{jobs}",
            f"O={self.outdir}",
        ]

    def _merge_cmdline(self, config_path: Path) -> str:
        text = config_path.read_text(encoding="utf-8")
        m = re.search(r'^CONFIG_CMDLINE="(.*)"$', text, re.M)
        tokens = m.group(1).split() if m else []
        existing_keys = {tok.split("=", 1)[0] for tok in tokens}
        for extra in self.cfg.cmdline_extra:
            key = extra.split("=", 1)[0]
            if key not in existing_keys:
                tokens.append(extra)
                existing_keys.add(key)
        return " ".join(tokens)

    def configure_defconfig(self) -> None:
        with self.runner.group("Generate & Verify Defconfig", self.state.timings, "Defconfig"):
            self.runner.env.update({
                "CC": "clang",
                "CXX": "clang++",
                "KCFLAGS": "-w",
                "HOSTCFLAGS": "-Wno-error -Wno-incompatible-pointer-types-discards-qualifiers",
                "KBUILD_BUILD_USER": self.cfg.build_user,
                "KBUILD_BUILD_HOST": self.cfg.build_host,
            })
            make_args = self._base_make_args(os.cpu_count() or 2)

            frag_path = self.ksrc / "arch" / "arm64" / "configs" / self.cfg.vendor_fragment if self.cfg.vendor_fragment else None
            if frag_path and frag_path.exists():
                self.runner.run(["make", *make_args, self.cfg.kernel_defconfig, self.cfg.vendor_fragment], cwd=self.ksrc)
            else:
                self.runner.run(["make", *make_args, self.cfg.kernel_defconfig], cwd=self.ksrc)

            flags: list[str] = ["--set-str", "DEFAULT_TCP_CONG", "bbr"]
            for opt in self.cfg.enable_configs:
                flags.extend(["-e", opt])
            for opt in self.cfg.disable_configs:
                flags.extend(["-d", opt])

            if self.cfg.cmdline_extra:
                merged_cmdline = self._merge_cmdline(self.outdir / ".config")
                flags.extend(["--set-str", "CONFIG_CMDLINE", merged_cmdline])

            if self.opts.ksu_mode == "ksu":
                flags.extend([
                    "-e", "KSU", "-e", "KPROBES", "-e", "KALLSYMS", "-e", "KALLSYMS_ALL",
                    "-e", "EXT4_FS", "-e", "HEADERS_INSTALL", "-e", "OVERLAY_FS",
                ])
                if self.opts.susfs:
                    flags.extend([
                        "-e", "KSU_SUSFS", "-e", "THREAD_INFO_IN_TASK",
                        "-e", "KSU_SUSFS_SUS_MAP", "-e", "KSU_SUSFS_SUS_PATH",
                        "-e", "KSU_SUSFS_SUS_MOUNT", "-e", "KSU_SUSFS_SUS_KSTAT",
                        "-e", "KSU_SUSFS_SPOOF_UNAME", "-e", "KSU_SUSFS_ENABLE_LOG",
                        "-e", "KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS",
                        "-e", "KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG",
                        "-e", "KSU_SUSFS_OPEN_REDIRECT",
                        "-e", "KSU_SUSFS_PRIORITY_UID_FILTER",
                    ])
                    if self.opts.ksu_hook == "susfs_inline":
                        flags.extend(["-d", "KSU_HOOK_TRACEPOINT", "-e", "KSU_HOOK_SUSFS_INLINE"])
                    else:
                        flags.extend(["-e", "KSU_HOOK_TRACEPOINT", "-d", "KSU_HOOK_SUSFS_INLINE"])
                else:
                    flags.extend(["-e", "KSU_HOOK_TRACEPOINT", "-d", "KSU_HOOK_SUSFS_INLINE"])

            if self.opts.nomount:
                flags.extend(["-e", "NOMOUNT"])

            commit_hash = self.runner.capture(["git", "rev-parse", "--short=12", "HEAD"], cwd=self.ksrc)
            kmi_gen = "8"
            for cand in (self.ksrc / "build.config.constants", self.ksrc / "common" / "build.config.constants"):
                if cand.exists():
                    if m := re.search(r"^KMI_GENERATION=(\S+)", cand.read_text(encoding="utf-8"), re.M):
                        kmi_gen = m.group(1)
                        break

            flags.extend([
                "--set-str", "CONFIG_LOCALVERSION", f"-android{self.cfg.android_release}-{kmi_gen}-g{commit_hash}",
                "-d", "CONFIG_LOCALVERSION_AUTO",
            ])

            lto_map = {
                "full": ["-d", "LTO_NONE", "-d", "LTO_CLANG_THIN", "-e", "LTO_CLANG", "-e", "LTO_CLANG_FULL"],
                "thin": ["-d", "LTO_NONE", "-d", "LTO_CLANG_FULL", "-e", "LTO_CLANG", "-e", "LTO_CLANG_THIN"],
                "none": ["-e", "LTO_NONE", "-d", "LTO_CLANG", "-d", "LTO_CLANG_FULL", "-d", "LTO_CLANG_THIN"],
            }
            flags.extend(lto_map[self.opts.effective_lto])

            self.runner.run(["./scripts/config", "--file", str(self.outdir / ".config"), *flags], cwd=self.ksrc, quiet=True)
            self.runner.run(["make", *make_args, "olddefconfig"], cwd=self.ksrc, quiet=True)

            cfg_text = (self.outdir / ".config").read_text(encoding="utf-8")
            required = list(self.cfg.required_configs)
            if self.opts.ksu_mode == "ksu":
                required.extend([
                    "CONFIG_KSU=y", "CONFIG_KPROBES=y", "CONFIG_KALLSYMS_ALL=y",
                    "CONFIG_EXT4_FS=y", "CONFIG_HEADERS_INSTALL=y",
                ])
                if self.opts.susfs:
                    required.append("CONFIG_KSU_SUSFS=y")
            if self.opts.nomount:
                required.append("CONFIG_NOMOUNT=y")

            missing = [opt for opt in required if not re.search(rf"^{re.escape(opt)}$", cfg_text, re.M)]
            if missing:
                raise BuildError(f"Required .config options missing: {', '.join(missing)}")
            self.runner.log("[+] Defconfig verified.")

    def optimize_swap_and_memory(self) -> None:
        with self.runner.group("Optimize Runner Memory, ZRAM & Swap"):
            subprocess.run(["sudo", "systemctl", "stop", "systemd-oomd"], check=False)
            pgrep = subprocess.run(["pgrep", "-f", r"Runner\.(Listener|Worker)"], capture_output=True, text=True)
            for pid in pgrep.stdout.split():
                subprocess.run(
                    ["sudo", "tee", f"/proc/{pid}/oom_score_adj"],
                    input="-1000\n", text=True, stdout=subprocess.DEVNULL, check=False,
                )

            for bloat in ("/usr/share/dotnet", "/opt/ghc", "/usr/local/lib/android", "/opt/hostedtoolcache/CodeQL"):
                if Path(bloat).exists():
                    subprocess.run(["sudo", "rm", "-rf", bloat], check=False)
            subprocess.run(["sudo", "apt-get", "clean"], check=False)

            for old_swap in ("/swapfile", "/mnt/swapfile"):
                if Path(old_swap).exists():
                    subprocess.run(["sudo", "swapoff", old_swap], check=False)
                    subprocess.run(["sudo", "rm", "-f", old_swap], check=False)

            if subprocess.run(["sudo", "modprobe", "zram"], check=False).returncode == 0:
                subprocess.run(["sudo", "swapoff", "/dev/zram0"], check=False)
                for sys_path, val in (
                    ("/sys/block/zram0/reset", "1"),
                    ("/sys/block/zram0/comp_algorithm", "zstd"),
                    ("/sys/block/zram0/disksize", "8G"),
                ):
                    subprocess.run(["sudo", "tee", sys_path], input=f"{val}\n", text=True, stdout=subprocess.DEVNULL, check=False)
                self.runner.run(["sudo", "mkswap", "/dev/zram0"], check=False, quiet=True)
                self.runner.run(["sudo", "swapon", "-p", "100", "/dev/zram0"], check=False, quiet=True)

            swap_path = "/swapfile"
            if Path("/mnt").is_mount() and shutil.disk_usage("/mnt").free >= 20 * (1024 ** 3):
                swap_path = "/mnt/swapfile"

            if subprocess.run(["sudo", "fallocate", "-l", "16G", swap_path], check=False).returncode != 0:
                self.runner.run(["sudo", "dd", "if=/dev/zero", f"of={swap_path}", "bs=1M", "count=16384", "status=none"])
            self.runner.run(["sudo", "chmod", "600", swap_path], quiet=True)
            self.runner.run(["sudo", "mkswap", swap_path], quiet=True)
            self.runner.run(["sudo", "swapon", "-p", "10", swap_path], quiet=True)
            subprocess.run(["sudo", "sysctl", "-w", "vm.swappiness=60"], check=False)
            self.runner.run(["swapon", "--show"], check=False)
            self.runner.run(["free", "-h"], check=False)

    def _create_shims(self) -> tuple[Path, Path]:
        ram_gb = total_ram_gb()
        lld_threads = 4 if ram_gb >= 24.0 else 2
        lld_bin = str(self.toolchain_bin / "ld.lld") if (self.toolchain_bin and (self.toolchain_bin / "ld.lld").exists()) else "ld.lld"

        linker_shim = self.work / "clang-lto-linker"
        lto_flags = (
            f"--threads={lld_threads} --thinlto-jobs={lld_threads}"
            if self.opts.effective_lto == "thin"
            else f"--threads={lld_threads}"
        )
        linker_shim.write_text(f'#!/usr/bin/env bash\nexec "{lld_bin}" "$@" {lto_flags}\n', encoding="utf-8")
        linker_shim.chmod(0o755)

        pahole_shim = self.work / "pahole-shim"
        pahole_shim.write_text(
            "#!/usr/bin/env bash\n"
            "ARGS=()\n"
            'for a in "$@"; do\n'
            '  case "$a" in -j|-j[0-9]*|--jobs|--jobs=*) continue ;; *) ARGS+=("$a") ;; esac\n'
            "done\n"
            f'exec "{self.pahole_prefix / "bin" / "pahole"}" "${{ARGS[@]}}" -j1\n',
            encoding="utf-8",
        )
        pahole_shim.chmod(0o755)
        return linker_shim, pahole_shim

    def compile_kernel(self) -> None:
        with self.runner.group(f"Compile Kernel ({self.opts.effective_lto} LTO)", self.state.timings, "Compile"):
            tmp_dir = self.work / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)

            cores = os.cpu_count() or 2
            jobs = max(1, cores - 1)
            linker_shim, pahole_shim = self._create_shims()

            make_cmd = [
                "ionice", "-c", "3", "nice", "-n", "10",
                "make",
                *self._base_make_args(jobs),
                "LOCALVERSION=",
                f"LD={linker_shim}",
                f"PAHOLE={pahole_shim}",
                "CC=clang",
                "CXX=clang++",
            ]
            if self.opts.ksu_mode == "ksu":
                make_cmd.extend([
                    "KSU_REQUIRE_PREINIT=1",
                    f"KSU_EXPECTED_SIZE2={self.cfg.ksu_expected_size2}",
                    f"KSU_EXPECTED_HASH2={self.cfg.ksu_expected_hash2}",
                    "KSU_SECOND_SIGNATURE_RELEASE=1",
                ])
            if self.opts.toolchain == "llvm-dev":
                make_cmd.append("KALLSYMS_EXTRA_PASS=1")

            self.runner.log(f"[*] Building with -j{jobs} ({cores} cores, RAM={total_ram_gb():.1f}GB, TMPDIR={tmp_dir})...")
            monitor = TelemetryMonitor(self.telemetry_file)
            monitor.start()
            t0 = time.monotonic()
            try:
                self.runner.run(make_cmd, cwd=self.ksrc, extra_env={"TMPDIR": str(tmp_dir)})
            finally:
                monitor.stop()
                shutil.rmtree(tmp_dir, ignore_errors=True)

            self.state.compile_time = fmt_duration(time.monotonic() - t0)
            self.runner.log(f"[+] Kernel compiled in {self.state.compile_time}")

    def verify_symbols(self) -> None:
        with self.runner.group("Verify Compiled Kernel Symbols"):
            symmap = self.outdir / "System.map"
            if not symmap.exists():
                vmlinux = self.outdir / "vmlinux"
                if not vmlinux.exists():
                    raise BuildError("Neither System.map nor vmlinux found in output directory.")
                nm_bin = str(self.toolchain_bin / "llvm-nm") if (self.toolchain_bin and (self.toolchain_bin / "llvm-nm").exists()) else "llvm-nm"
                symmap.write_text(self.runner.capture([nm_bin, str(vmlinux)]), encoding="utf-8")

            sym_text = symmap.read_text(encoding="utf-8", errors="replace")

            if self.opts.ksu_mode == "ksu":
                self.state.ksu_syms = len(re.findall(r" [TtDdBbRr] ksu_", sym_text))
                if self.state.ksu_syms == 0:
                    raise BuildError("No FinaSU (ksu_*) symbols found in compiled binary.")
                self.runner.log(f"[+] FinaSU symbols verified: {self.state.ksu_syms}")

                if self.opts.susfs:
                    self.state.susfs_syms = len(re.findall(r" [TtDdBbRr] susfs_", sym_text))
                    if self.state.susfs_syms == 0:
                        raise BuildError("No SuSFS (susfs_*) symbols found in compiled binary.")
                    self.runner.log(f"[+] SuSFS symbols verified: {self.state.susfs_syms}")

            if self.opts.nomount:
                self.state.nm_syms = len(re.findall(r"nomount", sym_text, re.IGNORECASE))
                if self.state.nm_syms == 0:
                    raise BuildError("No NoMount symbols found in compiled binary.")
                self.runner.log(f"[+] NoMount symbols verified: {self.state.nm_syms}")

    def package_anykernel(self) -> None:
        with self.runner.group("Package AnyKernel3 Zip", self.state.timings, "Packaging"):
            kernel_image = self.outdir / "arch" / "arm64" / "boot" / "Image"
            if not kernel_image.exists():
                raise BuildError(f"Compiled Image missing at {kernel_image}")

            shutil.rmtree(self.ak_tools / ".git", ignore_errors=True)
            shutil.copytree(self.ak_tools, self.ak_dir / "tools", dirs_exist_ok=True)
            shutil.rmtree(self.ak_tools, ignore_errors=True)

            for junk in (".git", ".github", "modules", "patch", "ramdisk", "README.md"):
                target = self.ak_dir / junk
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()

            ak_script = self.ak_dir / "anykernel.sh"
            ak_script.write_text(
                f"properties() {{ '\n"
                f"kernel.string={self.cfg.kernel_name} {self.opts.version} ({self.state.linux_version}) {self.opts.variant_label}\n"
                f"do.devicecheck=0\n"
                f"do.modules=0\n"
                f"do.systemless=0\n"
                f"do.cleanup=1\n"
                f"do.cleanuponabort=0\n"
                f"device.name1=\n"
                f"supported.versions=\n"
                f"supported.patchlevels=\n"
                f"supported.vendorpatchlevels=\n"
                f"'; }}\n\n"
                f"BLOCK=boot;\n"
                f"IS_SLOT_DEVICE=1;\n"
                f"RAMDISK_COMPRESSION=auto;\n"
                f"PATCH_VBMETA_FLAG=auto;\n\n"
                f". tools/ak3-core.sh;\n"
                f"split_boot;\n"
                f"flash_boot;\n",
                encoding="utf-8",
            )
            ak_script.chmod(0o755)
            for p in (self.ak_dir / "tools").rglob("*"):
                if p.is_file():
                    p.chmod(0o755)

            (self.ak_dir / "banner").write_text(
                f"{self.cfg.kernel_name} {self.opts.version} | Linux {self.state.linux_version} | {self.opts.variant_label}\n",
                encoding="utf-8",
            )
            shutil.copy2(kernel_image, self.ak_dir / "Image")

            zip_name = f"{self.cfg.kernel_name}-{self.opts.variant_label}-{self.opts.version}-{self.state.linux_version}.zip"
            zip_path = self.artifacts_dir / zip_name
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                for item in sorted(self.ak_dir.rglob("*")):
                    if item.is_file():
                        arcname = item.relative_to(self.ak_dir).as_posix()
                        zinfo = zipfile.ZipInfo.from_file(item, arcname)
                        zinfo.compress_type = zipfile.ZIP_DEFLATED
                        zf.writestr(zinfo, item.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

            self.runner.log(f"[+] Packaged AnyKernel3 archive: {zip_name} ({human_size(zip_path)})")
            print(f"::notice::Built {zip_name} ({human_size(zip_path)})", flush=True)

    def finalize_outputs(self) -> None:
        for pattern in ("*.zip", "config-*.txt"):
            for fpath in sorted(self.artifacts_dir.glob(pattern)):
                self.state.produced_files.append({
                    "name": fpath.name,
                    "size": human_size(fpath),
                    "sha256": sha256_file(fpath),
                })

        rej_files = sorted(self.ksrc.rglob("*.rej")) if self.ksrc.exists() else []
        if rej_files:
            rej_dir = self.artifacts_dir / f"rejected-patches-{self.opts.slug}"
            rej_dir.mkdir(parents=True, exist_ok=True)
            for rf in rej_files:
                shutil.copy2(rf, rej_dir / str(rf.relative_to(self.ksrc)).replace("/", "_"))

        manifest = {
            "config": dataclasses.asdict(self.cfg),
            "kernel_repo_slug": self.cfg.kernel_repo_slug,
            "options": dataclasses.asdict(self.opts),
            "variant_label": self.opts.variant_label,
            "slug": self.opts.slug,
            "effective_lto": self.opts.effective_lto,
            "state": dataclasses.asdict(self.state),
        }
        (self.artifacts_dir / f"manifest-{self.opts.slug}.json").write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

        report_md = self.artifacts_dir / f"error-report-{self.opts.slug}.md"
        errors_txt = self.artifacts_dir / f"errors-only-{self.opts.slug}.txt"
        analysis = LogAnalyzer.write_report(
            title=self.opts.variant_label,
            log_file=self.log_file,
            report_md=report_md,
            errors_txt=errors_txt,
            telemetry_file=self.telemetry_file,
            search_rej_root=self.ksrc,
            check_dmesg=True,
        )

        ksu_row = (
            f"| **FinaSU** | ✅ Enabled | `{self.state.finasu_ver or 'HEAD'}` (`{self.state.finasu_branch}`, Hook: `{self.opts.ksu_hook}`) | `{self.state.ksu_syms}` symbols |"
            if self.opts.ksu_mode == "ksu"
            else "| **FinaSU** | ❌ Disabled | Vanilla Build | `-` |"
        )
        susfs_row = (
            f"| **SuSFS** | ✅ Enabled | `{self.state.susfs_version or 'unknown'}` (`{self.state.susfs_branch}`) | `{self.state.susfs_syms}` symbols |"
            if (self.opts.ksu_mode == "ksu" and self.opts.susfs)
            else "| **SuSFS** | ❌ Disabled | Not included | `-` |"
        )
        nm_row = (
            f"| **NoMount** | ✅ Enabled | Branch: `{self.state.nomount_branch}` | `{self.state.nm_syms}` symbols |"
            if self.opts.nomount
            else "| **NoMount** | ❌ Disabled | Not included | `-` |"
        )

        timing_str = " | ".join(f"{k}: `{v}`" for k, v in self.state.timings.items()) or "N/A"
        fixes_str = ", ".join(f"`{fx}`" for fx in self.state.applied_fixes) or "None"
        artifact_rows = [
            f"| `{f['name']}` | `{f['size']}` | `{f['sha256']}` |"
            for f in self.state.produced_files
        ] or ["| *None* | `-` | `-` |"]

        summary = [
            f"## Kernel Build Dashboard: `{self.opts.variant_label}` (`{self.state.status}`)",
            "",
            "| Property | Value |",
            "| :--- | :--- |",
            f"| **Kernel** | `{self.cfg.kernel_name} {self.opts.version}` |",
            f"| **Linux Version** | `{self.state.linux_version}` (Android {self.cfg.android_release}) |",
            f"| **Source** | [`{self.cfg.kernel_repo_slug}`](https://github.com/{self.cfg.kernel_repo_slug}/tree/{self.cfg.kernel_branch}) (`{self.cfg.kernel_branch}`) |",
            f"| **Toolchain** | `{self.state.toolchain_id}` — `{self.state.compiler_string}` (pahole `{self.state.pahole_version}`) |",
            f"| **LTO Mode** | `{self.opts.effective_lto}` |",
            f"| **Applied Fixes** | {fixes_str} |",
            f"| **Stage Timings** | {timing_str} |",
            "",
            "### Feature Integration & Binary Symbol Verification",
            "| Feature | Status | Details | Verified Symbols |",
            "| :--- | :--- | :--- | :--- |",
            ksu_row,
            susfs_row,
            nm_row,
            "",
            "### Produced Artifacts & SHA256",
            "| File | Size | SHA256 |",
            "| :--- | :--- | :--- |",
            *artifact_rows,
        ]

        if analysis["error_count"] or analysis["oom_lines"] or analysis["rej_files"]:
            summary.extend([
                "",
                "<details>",
                f"<summary>Auto-Extracted Diagnostics ({analysis['error_count']} error blocks, {len(analysis['oom_lines'])} OOM events)</summary>",
                "",
            ])
            if analysis["oom_lines"]:
                summary.append("**OOM Killer Detected:**\n```text\n" + "\n".join(analysis["oom_lines"][-5:]) + "\n```")
            if analysis["top_blocks"]:
                summary.append("**Top Matched Errors:**\n```text\n" + "\n\n".join(analysis["top_blocks"]) + "\n```")
            summary.extend([
                f"\nFull report saved to `error-report-{self.opts.slug}.md`.",
                "</details>",
            ])

        append_github_summary("\n".join(summary))


def resolve_auto_version(requested: str, repo: str) -> str:
    req = requested.strip()
    if req and req.lower() != "auto":
        return req
    if not repo:
        return "v1.0"
    res = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases?per_page=100", "--jq", ".[].tag_name"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        print(f"::warning::Failed to query releases for {repo}; defaulting to v1.0", file=sys.stderr)
        return "v1.0"
    versions: list[tuple[int, int]] = []
    for tag in res.stdout.splitlines():
        if m := re.fullmatch(r"v(\d+)\.(\d+)(?:-\d{4}\.\d{2}\.\d{2}(?:\.\d+)?)?", tag.strip()):
            versions.append((int(m.group(1)), int(m.group(2))))
    if not versions:
        return "v1.0"
    major, minor = max(versions)
    return f"v{major}.{minor + 1}"


def cmd_matrix(args: argparse.Namespace) -> None:
    cfg = ProjectConfig.from_toml(Path(args.config))
    entries: list[dict[str, Any]] = []

    if str_to_bool(args.ksu):
        entries.append(
            {"name": f"{cfg.kernel_version}-FinaSU+SuSFS", "slug": "finasu-susfs", "ksu_mode": "ksu", "susfs": True}
        )

    if not entries:
        print("::error::No build variant selected. Enable build_ksu.", file=sys.stderr)
        sys.exit(1)

    version = resolve_auto_version(args.version, args.repo)
    append_github_output("matrix", json.dumps({"include": entries}))
    append_github_output("version", version)
    print(f"::notice::Generated {len(entries)} build variant(s): {[e['name'] for e in entries]} | version={version}")


def cmd_build(args: argparse.Namespace) -> None:
    cfg = ProjectConfig.from_toml(Path(args.config))
    opts = BuildOptions(
        variant_name=args.variant_name,
        ksu_mode=args.ksu_mode,
        susfs=str_to_bool(args.susfs),
        version=args.version,
        toolchain=args.toolchain,
        custom_toolchain_url=args.custom_toolchain_url.strip(),
        dry_run=str_to_bool(args.dry_run),
        lto=args.lto,
        ksu_hook=args.ksu_hook,
        nomount=str_to_bool(args.nomount),
    )
    KernelBuilder(cfg, opts).run()


def cmd_recover_logs(args: argparse.Namespace) -> None:
    art_dir = Path(args.artifacts_dir)
    art_dir.mkdir(parents=True, exist_ok=True)

    if list(art_dir.glob("error-report-*.md")):
        print("[+] Variant error reports already present; skipping raw API recovery.")
        return

    print("[!] Variant report missing (likely runner OOM/crash). Recovering raw job logs via GitHub API...")
    res = subprocess.run(
        [
            "gh", "api", f"repos/{args.repo}/actions/runs/{args.run_id}/jobs?per_page=100",
            "--jq", '.jobs[] | select(.conclusion == "failure" or .conclusion == "cancelled") | select(.name | startswith("Build")) | .id',
        ],
        capture_output=True,
        text=True,
    )
    for jid in res.stdout.split():
        raw_log = art_dir / f"gh-raw-job-{jid}.log"
        dl = subprocess.run(["gh", "api", f"repos/{args.repo}/actions/jobs/{jid}/logs"], capture_output=True)
        if dl.returncode != 0:
            continue
        raw_log.write_bytes(dl.stdout)
        crash_md = art_dir / f"crash-report-job-{jid}.md"
        LogAnalyzer.write_report(title=f"Runner Crash Job {jid}", log_file=raw_log, report_md=crash_md)
        append_github_summary(crash_md.read_text(encoding="utf-8"))


def cmd_release(args: argparse.Namespace) -> None:
    art_dir = Path(args.artifacts_dir)
    manifests = sorted(art_dir.glob("manifest-*.json"))
    if not manifests:
        raise BuildError(f"No manifest-*.json files found in {art_dir}")

    builds = [json.loads(p.read_text(encoding="utf-8")) for p in manifests]
    rep = next((b for b in builds if b["options"]["susfs"]), builds[0])

    zips = sorted(art_dir.glob("*.zip"))
    if not zips:
        raise BuildError("No .zip deliverables found for release.")

    sha_map = {f.name: sha256_file(f) for f in zips}
    (art_dir / "checksums.sha256").write_text(
        "\n".join(f"{sha_map[f.name]}  {f.name}" for f in zips) + "\n", encoding="utf-8"
    )

    cfg = rep["config"]
    st = rep["state"]
    tag = rep["options"]["version"]
    release_name = f"{cfg['kernel_name']} {tag}"
    base_dl = f"https://github.com/{args.repo}/releases/download/{tag}"

    artifact_table = "\n".join(
        f"| [`{f.name}`]({base_dl}/{f.name}) | `{human_size(f)}` | `{sha_map[f.name][:16]}...` |"
        for f in zips
    )
    changelogs = st.get("changelogs", {})

    body = f"""### {release_name} (Android {cfg['android_release']} | Linux {st['linux_version']})

## Build Information
- **Kernel Version:** `{st['linux_version']}` (`Android{cfg['android_release']}-{cfg['kernel_version']}`)
- **Kernel Source:** [`{rep['kernel_repo_slug']}`](https://github.com/{rep['kernel_repo_slug']}/tree/{cfg['kernel_branch']}) (`{cfg['kernel_branch']}`)
- **Toolchain:** `{st.get('toolchain_id', 'custom')}` — `{st['compiler_string']}` (pahole `{st.get('pahole_version', 'N/A')}`)
- **LTO Mode:** `{args.lto.capitalize()}`
- **FinaSU Hook:** `{args.ksu_hook}`
- **SuSFS Version:** `{st.get('susfs_version') or 'Not included'}`
- **NoMount:** `{'Enabled' if str_to_bool(args.nomount) else 'Disabled'}`

---

## Downloads & Verification

| File | Size | SHA256 (Prefix) |
| :--- | :--- | :--- |
{artifact_table}

- [`checksums.sha256` (Full SHA256)]({base_dl}/checksums.sha256)

---

## Latest Commits

### Kernel Source (`{cfg['kernel_branch']}`)
{changelogs.get('kernel', '*No changelog available*')}

### FinaSU (`{st.get('finasu_branch', 'dev')}`)
{changelogs.get('finasu', '*No changelog available*')}

### SuSFS (`{st.get('susfs_branch', 'gki-android15-6.6')}`)
{changelogs.get('susfs', '*No changelog available*')}

### NoMount (`{st.get('nomount_branch', 'dev')}`)
{changelogs.get('nomount', '*No changelog available*')}
"""
    (art_dir / "release-body.md").write_text(body.strip() + "\n", encoding="utf-8")
    append_github_output("tag", tag)
    append_github_output("release_name", release_name)
    print(f"[+] Prepared release notes & checksums for {release_name}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Android Kernel CI Builder")
    sub = parser.add_subparsers(dest="command", required=True)

    p_mat = sub.add_parser("matrix")
    p_mat.add_argument("--config", default="kernel.toml")
    p_mat.add_argument("--ksu", required=True)
    p_mat.add_argument("--version", default="auto")
    p_mat.add_argument("--repo", default="")
    p_mat.set_defaults(func=cmd_matrix)

    p_bld = sub.add_parser("build")
    p_bld.add_argument("--config", default="kernel.toml")
    p_bld.add_argument("--variant-name", required=True)
    p_bld.add_argument("--ksu-mode", required=True, choices=["ksu"])
    p_bld.add_argument("--susfs", required=True)
    p_bld.add_argument("--version", required=True)
    p_bld.add_argument("--toolchain", required=True, choices=["llvm-dev", "aosp-dev", "neutron", "custom-url"])
    p_bld.add_argument("--custom-toolchain-url", default="")
    p_bld.add_argument("--dry-run", required=True)
    p_bld.add_argument("--lto", required=True, choices=["full", "thin", "none"])
    p_bld.add_argument("--ksu-hook", required=True, choices=["susfs_inline", "tracepoint"])
    p_bld.add_argument("--nomount", required=True)
    p_bld.set_defaults(func=cmd_build)

    p_rec = sub.add_parser("recover-logs")
    p_rec.add_argument("--artifacts-dir", required=True)
    p_rec.add_argument("--repo", required=True)
    p_rec.add_argument("--run-id", required=True)
    p_rec.set_defaults(func=cmd_recover_logs)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("--artifacts-dir", required=True)
    p_rel.add_argument("--repo", required=True)
    p_rel.add_argument("--lto", required=True)
    p_rel.add_argument("--ksu-hook", required=True)
    p_rel.add_argument("--nomount", required=True)
    p_rel.set_defaults(func=cmd_release)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        args.func(args)
    except (BuildError, FixError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
