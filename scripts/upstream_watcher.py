from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any


class WatcherError(RuntimeError):
    pass


def str_to_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def run_cmd(
    cmd: list[str],
    input_data: bytes | str | None = None,
    check: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if extra_env:
        env.update(extra_env)
    is_bytes = isinstance(input_data, bytes)
    res = subprocess.run(
        cmd,
        input=input_data,
        env=env,
        capture_output=True,
        text=not is_bytes,
    )
    stdout = res.stdout.decode("utf-8", errors="replace") if is_bytes else res.stdout
    stderr = res.stderr.decode("utf-8", errors="replace") if is_bytes else res.stderr
    if check and res.returncode != 0:
        raise WatcherError(f"Command failed (exit {res.returncode}): {' '.join(cmd)}\n{stderr.strip()}")
    return subprocess.CompletedProcess(cmd, res.returncode, stdout, stderr)


def ls_remote_head(repo: str, branch: str) -> str | None:
    target_ref = f"refs/heads/{branch}"
    res = run_cmd(["git", "ls-remote", "--heads", repo, target_ref], check=True)
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == target_ref:
            return parts[0]
    return None


def gh_latest_path_sha(repo: str, branch: str, watch_path: str) -> str:
    slug = repo.removeprefix("https://github.com/").removesuffix(".git")
    res = run_cmd(
        ["gh", "api", f"repos/{slug}/commits?sha={branch}&path={watch_path}&per_page=1", "--jq", ".[0].sha"],
        check=True,
    )
    sha = res.stdout.strip()
    if not sha or sha == "null":
        raise WatcherError(f"Could not resolve commit for {slug}@{branch}:{watch_path}")
    return sha


def resolve_upstream(name: str, repo: str, branches: list[str], watch_path: str = "") -> dict[str, str]:
    for branch in branches:
        sha = ls_remote_head(repo, branch)
        if sha:
            if watch_path and repo.startswith("https://github.com/"):
                sha = gh_latest_path_sha(repo, branch, watch_path)
            return {"name": name, "repo": repo, "branch": branch, "sha": sha, "path": watch_path}
    raise WatcherError(f"Could not resolve any branch for {name} ({repo}): {branches}")


def fetch_state(state_branch: str) -> tuple[dict[str, Any] | None, str | None]:
    ref_spec = f"refs/heads/{state_branch}:refs/remotes/origin/{state_branch}"
    res = run_cmd(["git", "fetch", "--depth=1", "origin", ref_spec], check=False)
    if res.returncode != 0:
        return None, None
    parent = run_cmd(["git", "rev-parse", f"refs/remotes/origin/{state_branch}"]).stdout.strip()
    show = run_cmd(["git", "show", f"{parent}:state.json"], check=False)
    if show.returncode != 0:
        return None, parent
    try:
        return json.loads(show.stdout), parent
    except json.JSONDecodeError:
        return None, parent


def push_state(state_branch: str, state: dict[str, Any], parent: str | None, reason: str) -> None:
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    blob = run_cmd(["git", "hash-object", "-w", "--stdin"], input_data=payload).stdout.strip()
    tree_entry = f"100644 blob {blob}\tstate.json\n"
    tree = run_cmd(["git", "mktree"], input_data=tree_entry).stdout.strip()

    commit_cmd = ["git", "commit-tree", tree, "-m", reason]
    if parent:
        commit_cmd.extend(["-p", parent])
    git_identity = {
        "GIT_AUTHOR_NAME": "github-actions[bot]",
        "GIT_AUTHOR_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
        "GIT_COMMITTER_NAME": "github-actions[bot]",
        "GIT_COMMITTER_EMAIL": "41898282+github-actions[bot]@users.noreply.github.com",
    }
    commit_sha = run_cmd(commit_cmd, extra_env=git_identity).stdout.strip()
    run_cmd(["git", "push", "origin", f"{commit_sha}:refs/heads/{state_branch}"])


def has_active_build(workflow: str, repo: str) -> bool:
    res = run_cmd(
        ["gh", "run", "list", "--repo", repo, "--workflow", workflow, "--limit", "10", "--json", "status"],
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return False
    active_states = {"queued", "in_progress", "waiting", "pending", "requested"}
    runs = json.loads(res.stdout)
    return any(str(r.get("status", "")).lower() in active_states for r in runs)


def trigger_build(workflow: str, repo: str, ref: str, watcher_cfg: dict[str, Any]) -> str:
    cmd = [
        "gh", "workflow", "run", workflow,
        "--repo", repo,
        "--ref", ref,
        "-f", f"toolchain={watcher_cfg.get('toolchain', 'llvm-dev')}",
        "-f", "dry_run=false",
        "-f", f"lto={watcher_cfg.get('lto', 'full')}",
        "-f", f"ksu_hook={watcher_cfg.get('ksu_hook', 'susfs_inline')}",
    ]
    res = run_cmd(cmd)
    return res.stdout.strip()


def write_summary(
    current: dict[str, dict[str, str]],
    previous: dict[str, dict[str, str]],
    changed: list[str],
    action_note: str,
) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    rows: list[str] = []
    for key in ("kernel", "finasu", "susfs", "nomount"):
        cur = current[key]
        old = previous.get(key, {})
        old_sha = str(old.get("sha", ""))[:10] or "none"
        new_sha = cur["sha"][:10]
        scope = f"`{cur['branch']}` (`{cur['path']}`)" if cur.get("path") else f"`{cur['branch']}`"
        status = "Updated" if key in changed else "Up to date"
        rows.append(f"| **{key}** | {scope} | `{old_sha}` | `{new_sha}` | {status} |")

    md = "\n".join([
        "## Upstream Watcher Report",
        "",
        "| Component | Tracked | Previous SHA | Current SHA | Status |",
        "| :--- | :--- | :--- | :--- | :--- |",
        *rows,
        "",
        f"**Action:** {action_note}",
        "",
    ])
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write(md)


def main() -> None:
    parser = argparse.ArgumentParser(description="Upstream Kernel Watcher")
    parser.add_argument("--config", default="kernel.toml")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--force", default="false")
    args = parser.parse_args()

    raw = tomllib.loads(Path(args.config).read_text(encoding="utf-8"))
    k = raw["kernel"]
    s = raw["sources"]
    w = raw.get("watcher", {})

    workflow = str(w.get("workflow", "kernel-build.yml"))
    state_branch = str(w.get("state_branch", "watcher-state"))
    trigger_on_first_run = bool(w.get("trigger_on_first_run", False))
    force_build = str_to_bool(args.force)

    targets = [
        ("kernel", k["repo"], [k["branch"]], ""),
        ("finasu", s["finasu_repo"], list(s["finasu_branches"]), str(w.get("finasu_watch_path", ""))),
        ("susfs", s["susfs_repo"], list(s["susfs_branches"]), ""),
        ("nomount", s["nomount_repo"], list(s["nomount_branches"]), str(w.get("nomount_watch_path", ""))),
    ]

    current: dict[str, dict[str, str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(resolve_upstream, name, repo, branches, watch_path): name
            for name, repo, branches, watch_path in targets
        }
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            entry: dict[str, str] = {"repo": res["repo"], "branch": res["branch"], "sha": res["sha"]}
            if res["path"]:
                entry["path"] = res["path"]
            current[res["name"]] = entry

    prev_state, parent_commit = fetch_state(state_branch)
    prev_sources: dict[str, dict[str, str]] = prev_state.get("sources", {}) if prev_state else {}
    is_first_run = prev_state is None

    changed: list[str] = []
    for name in ("kernel", "finasu", "susfs", "nomount"):
        old_entry = prev_sources.get(name, {})
        if (
            old_entry.get("sha") != current[name]["sha"]
            or old_entry.get("branch") != current[name]["branch"]
            or old_entry.get("path", "") != current[name].get("path", "")
        ):
            changed.append(name)

    new_state: dict[str, Any] = {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "sources": current,
    }

    if is_first_run and not trigger_on_first_run and not force_build:
        push_state(state_branch, new_state, parent_commit, "Initialize upstream watcher baseline")
        note = "Initialized baseline in `watcher-state` branch; no build triggered."
        print(f"[*] {note}")
        write_summary(current, prev_sources, [], note)
        return

    if not changed and not force_build:
        note = "No upstream updates found; skipped build."
        print(f"[*] {note}")
        write_summary(current, prev_sources, changed, note)
        return

    if has_active_build(workflow, args.repo):
        note = f"Update detected ({', '.join(changed) or 'forced'}), but `{workflow}` is already running; deferred."
        print(f"[!] {note}")
        write_summary(current, prev_sources, changed, note)
        return

    dispatch_out = trigger_build(workflow, args.repo, args.ref, w)
    changed_label = ", ".join(changed) if changed else "manual force"
    reason = f"Trigger {workflow} ({changed_label})"
    new_state["last_trigger_reason"] = reason
    push_state(state_branch, new_state, parent_commit, reason)

    note = f"Triggered `{workflow}` ({', '.join(changed) if changed else 'force_build'})."
    if dispatch_out:
        note += f" {dispatch_out}"
    print(f"[+] {note}")
    write_summary(current, prev_sources, changed, note)


if __name__ == "__main__":
    try:
        main()
    except WatcherError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        sys.exit(1)
