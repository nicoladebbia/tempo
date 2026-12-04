#!/usr/bin/env python3
"""cleanup.py — find and remove leftover Tempo worktrees, simulators and build caches.

Dry run by default: prints what it would remove and how much space that frees.
Pass --yes to actually remove it.

    scripts/cleanup.py            # dry run
    scripts/cleanup.py --yes      # remove

What counts as "not used any more":
  Worktree folder  no uncommitted changes, nothing running inside it, no open PR,
                   no activity for --idle-hours (default 24). Removing the folder
                   KEEPS its branch, so no commits are lost. The branch itself is
                   deleted only when all its commits are already in origin/main.
                   With --stale-days N, an agent worktree (agent-*) untouched for
                   N days no longer stays just because it holds ignored files
                   (screenshots and the like); uncommitted changes still keep it.
                   A lock left by an agent process that no longer runs is released.
  Simulator        a shut-down "Tempo · <worktree>" simulator (made by sim.sh) whose
                   worktree is gone. With --legacy-sims, also shut-down simulators
                   with "Tempo" in the name from before sim.sh (Tempo-R1-A, Tempo T2…).
                   Booted and stock simulators ("iPhone 17") are never touched.
  Build cache      a DerivedData folder (Xcode's, /tmp, or a Claude scratchpad)
                   whose project is gone or that hasn't been built in
                   --idle-hours. The main repo's Xcode cache (used for ⌘R on the
                   iPhone) is always kept.
"""

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from datetime import timezone
from pathlib import Path

HOME = Path.home()
XCODE_DD = HOME / "Library/Developer/Xcode/DerivedData"
SCRATCH_ROOTS = [Path("/private/tmp")]


def run(*cmd, cwd=None, check=False):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"[ERR] {' '.join(cmd)}: {r.stderr.strip()}")
    return r.stdout.strip() if r.returncode == 0 else None


def git(*args, cwd):
    return run("git", *args, cwd=cwd)


def size_kb(path):
    out = run("du", "-sk", str(path))
    return int(out.split()[0]) if out else 0


def human(kb):
    gb = kb / 1024 / 1024
    return f"{gb:.1f} GB" if gb >= 1 else f"{kb / 1024:.0f} MB"


def recent(paths, cutoff):
    """True if any of the given files/dirs (or their direct children) changed after cutoff."""
    for p in paths:
        try:
            if p.stat().st_mtime > cutoff:
                return True
            if p.is_dir():
                for c in os.scandir(p):
                    if c.stat(follow_symlinks=False).st_mtime > cutoff:
                        return True
        except OSError:
            pass
    return False


def tree_recent(root, cutoff):
    """Any file in the worktree touched after cutoff (skips build output).
    Judged by output, not exit code: find exits 1 on one unreadable dir even after a match."""
    r = subprocess.run(
        [
        "find",
        str(root),
        "(",
        "-name",
        "DerivedData",
        "-o",
        "-name",
        ".build",
        "-o",
        "-name",
        "build",
        "-o",
        "-name",
        "node_modules",
        ")",
        "-prune",
        "-o",
        "-type",
        "f",
        "-newermt",
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cutoff)),
        "-print",
        "-quit",
        ],
        capture_output=True,
        text=True,
    )
    return bool(r.stdout.strip())


def sim_slug(root, main_root):
    """Same naming as scripts/sim.sh."""
    if root == main_root:
        return "main"
    base = root.name
    if base.startswith("tempo-"):
        base = base[len("tempo-") :]
    if base.startswith("agent-"):
        base = base[:13]
    return base


# Ignored files that are only build output; any other ignored file (.env,
# Secrets.xcconfig, *.p8, .plans/…) would be lost by `worktree remove --force`.
DISPOSABLE_IGNORED = ("DerivedData/", ".build/", "build/", "build_sim/", "node_modules/", "xcuserdata/", ".DS_Store", ".serena/", ".ruff_cache/", "__pycache__/")


def keep_reason(path, branch, prs, cutoff, idle_hours, main_root, stale_cutoff=None):
    """Why this worktree must stay, or None if it is unused. Any failed check = keep."""
    status = git("status", "--porcelain", "--ignored", cwd=path)
    if status is None:
        return "git status failed"
    dirty, precious = [], []
    for l in status.splitlines():
        if l.startswith("!! "):
            if not any(seg in l[3:] or l[3:].endswith(seg.rstrip("/")) for seg in DISPOSABLE_IGNORED):
                precious.append(l[3:])
        elif not l.endswith(".xcscheme"):
            dirty.append(l)
    if dirty:
        return f"{len(dirty)} uncommitted change(s)"
    abandoned = (
        stale_cutoff is not None
        and path.name.startswith("agent-")
        and not tree_recent(path, stale_cutoff)
    )
    if precious and not abandoned:
        return f"ignored files that would be lost: {', '.join(precious[:3])}"
    if any(c == path or path in c.parents for c in process_cwds()):
        return "a process is running inside it"
    if branch and "OPEN" in prs.get(branch, set()):
        return "open PR"
    if tree_recent(path, cutoff):
        return f"used in the last {idle_hours:g}h"
    if not branch:
        head = git("rev-parse", "HEAD", cwd=path)
        if head is None or git("merge-base", "--is-ancestor", head, "origin/main", cwd=main_root) is None:
            return "detached HEAD with commits not in main"
    return None


def fully_in_main(branch, main_root):
    """Every commit already in origin/main: an ancestor, or (squash/rebase merges)
    every patch present per `git cherry` and no merge commits that cherry would skip."""
    if git("merge-base", "--is-ancestor", branch, "origin/main", cwd=main_root) is not None:
        return True
    cherry = git("cherry", "origin/main", branch, cwd=main_root)
    merges = git("rev-list", "--merges", f"origin/main..{branch}", cwd=main_root)
    return cherry is not None and merges == "" and not any(l.startswith("+") for l in cherry.splitlines())


def dead_lock(reason):
    """True when a worktree lock names the pid of the agent that made it and that
    process is gone. Any other lock (no pid, pid alive or not ours to ask) stays."""
    m = re.search(r"\(pid (\d+)\b", reason or "")
    if not m:
        return False
    try:
        os.kill(int(m.group(1)), 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def process_cwds():
    out = run("lsof", "-a", "-d", "cwd", "-Fn") or ""
    return [Path(line[1:]) for line in out.splitlines() if line.startswith("n/")]


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--yes", action="store_true", help="actually remove (default: dry run)"
    )
    ap.add_argument(
        "--legacy-sims",
        action="store_true",
        help='also delete shut-down pre-sim.sh simulators with "Tempo" in the name',
    )
    ap.add_argument(
        "--idle-hours",
        type=float,
        default=24,
        help="untouched for this long = unused (default 24)",
    )
    ap.add_argument(
        "--stale-days",
        type=float,
        default=0,
        help="agent-* worktrees untouched for this many days go even if they hold "
        "ignored files (default 0 = off)",
    )
    args = ap.parse_args()
    cutoff = time.time() - args.idle_hours * 3600
    stale_cutoff = time.time() - args.stale_days * 86400 if args.stale_days > 0 else None

    here = run("git", "rev-parse", "--show-toplevel", check=True)
    common = Path(
        run(
            "git", "rev-parse", "--path-format=absolute", "--git-common-dir", check=True
        )
    )
    main_root = common.parent
    this_root = Path(here)

    git("fetch", "--quiet", "origin", cwd=main_root)
    prs = {}
    pr_json = run(
        "gh",
        "pr",
        "list",
        "--state",
        "all",
        "--limit",
        "500",
        "--json",
        "headRefName,state",
        cwd=main_root,
    )
    if pr_json is None:
        sys.exit(
            "[ERR] `gh pr list` failed — cannot tell which branches have open PRs. Run `gh auth status`."
        )
    for pr in json.loads(pr_json):
        prs.setdefault(pr["headRefName"], set()).add(pr["state"])

    # ---- worktrees -------------------------------------------------------
    porcelain = git("worktree", "list", "--porcelain", cwd=main_root) or ""
    worktrees = []
    cur = {}
    for line in porcelain.splitlines() + [""]:
        if not line:
            if cur:
                worktrees.append(cur)
            cur = {}
        elif line.startswith("worktree "):
            cur["path"] = Path(line[len("worktree ") :])
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch refs/heads/") :]
        elif line.startswith("locked"):
            cur["lock"] = line[len("locked") :].strip()

    kept_roots, remove_wt = [main_root, this_root], []
    for wt in worktrees:
        path, branch = wt["path"], wt.get("branch")
        if path in (main_root, this_root):
            continue
        if not path.exists():
            continue  # stale entry; `git worktree prune` handles it
        reason = keep_reason(path, branch, prs, cutoff, args.idle_hours, main_root, stale_cutoff)
        if reason:
            kept_roots.append(path)
            print(f"  keep    {path}  ({reason})")
            continue
        merged = bool(branch) and fully_in_main(branch, main_root)
        remove_wt.append((path, branch, merged, wt.get("lock")))

    # ---- simulators ------------------------------------------------------
    kept_sims = {f"Tempo · {sim_slug(r, main_root)}" for r in kept_roots}
    devs = json.loads(
        run("xcrun", "simctl", "list", "devices", "-j") or '{"devices": {}}'
    )["devices"]
    remove_sims = []
    for runtime_devs in devs.values():
        for d in runtime_devs:
            name = d["name"]
            ours = name.startswith("Tempo · ") or (
                args.legacy_sims and "tempo" in name.lower()
            )
            if not ours:
                continue
            if d["state"] != "Shutdown" or name in kept_sims:
                print(
                    f'  keep    sim "{name}" ({"in use" if d["state"] != "Shutdown" else "worktree kept"})'
                )
                continue
            remove_sims.append((name, d["udid"], Path(d.get("dataPath", "")).parent))

    # ---- build caches ----------------------------------------------------
    remove_dd = []
    main_project = (main_root / "Tempo/Tempo.xcodeproj").resolve()
    if XCODE_DD.is_dir():
        for d in XCODE_DD.iterdir():
            if not d.name.startswith("Tempo-"):
                continue
            try:
                info = plistlib.loads((d / "info.plist").read_bytes())
            except Exception:
                info = {}
            ws = Path(info.get("WorkspacePath", "/nonexistent"))
            last = info.get("LastAccessedDate")
            last_ts = (
                last.replace(tzinfo=timezone.utc).timestamp()
                if last
                else d.stat().st_mtime
            )
            if ws.exists() and ws.resolve() == main_project:
                continue
            if not ws.exists() or (
                last_ts < cutoff and not recent([d / "Logs/Build"], cutoff)
            ):
                remove_dd.append(d)

    seen = set()
    candidates = [
        p for p in Path("/private/tmp").iterdir() if p.is_dir() and not p.is_symlink()
    ]
    claude_tmp = Path(f"/private/tmp/claude-{os.getuid()}")
    if claude_tmp.is_dir():
        candidates += [p for p in claude_tmp.glob("*/*/scratchpad/*") if p.is_dir()]
    keep_dds = {(r / "DerivedData").resolve() for r in kept_roots}
    for d in candidates:
        r = d.resolve()
        if r in seen or r in keep_dds:
            continue
        seen.add(r)
        if not (
            (d / "Build/Intermediates.noindex").is_dir()
            or (d / "Build/Products").is_dir()
        ):
            continue
        if recent([d / "info.plist", d / "Logs/Build", d / "Build/Products"], cutoff):
            continue
        remove_dd.append(d)

    # ---- report ----------------------------------------------------------
    total = 0
    print("\nWorktree folders to remove (branches are kept unless already in main):")
    for path, branch, merged, _lock in remove_wt:
        kb = size_kb(path)
        total += kb
        print(
            f"  {human(kb):>8}  {path}  [{branch or 'detached'}{', branch deleted: in main' if merged else ''}]"
        )
    print("\nSimulators to delete:")
    for name, udid, data in remove_sims:
        kb = size_kb(data) if data.exists() else 0
        total += kb
        print(f"  {human(kb):>8}  {name}  ({udid})")
    print("\nBuild caches to delete:")
    for d in remove_dd:
        kb = size_kb(d)
        total += kb
        print(f"  {human(kb):>8}  {d}")
    print(f"\nTotal: {human(total)}")

    if not args.yes:
        print("\nDry run — nothing removed. Re-run with --yes to remove the above.")
        return

    sims_by_name = {
        d["name"]: d for runtime_devs in devs.values() for d in runtime_devs
    }
    for path, branch, merged, lock in remove_wt:
        # Minutes may have passed since planning (du); check again right before.
        reason = keep_reason(path, branch, prs, cutoff, args.idle_hours, main_root, stale_cutoff)
        if reason:
            print(f"  [SKIP] {path}: {reason}")
            continue
        if lock is not None and dead_lock(lock):
            git("worktree", "unlock", str(path), cwd=main_root)
        if git("worktree", "remove", "--force", str(path), cwd=main_root) is None:
            print(f"  [WARN] could not remove {path}")
            continue
        print(f"  [OK] removed {path}")
        if merged and branch:
            git("branch", "-D", branch, cwd=main_root)
        sim = sims_by_name.get(f"Tempo · {sim_slug(path, main_root)}")
        if sim and sim["state"] == "Shutdown":
            run("xcrun", "simctl", "delete", sim["udid"])
    git("worktree", "prune", cwd=main_root)
    for name, udid, _ in remove_sims:
        run("xcrun", "simctl", "delete", udid)
    for d in remove_dd:
        shutil.rmtree(d, ignore_errors=True)
    print("\nDone.")


if __name__ == "__main__":
    main()
