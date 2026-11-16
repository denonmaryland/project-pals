"""Landing without re-merge churn (T228).

A topic is tested on some main, asks on Home to land, and waits for the owner's click. Meanwhile
another topic lands, so main moves. The old way: merge main again and rerun the full suite, every
time, for every waiting topic. Now:

  - `pal landing ask <Pal#topic>` puts the Land ask on Home with the exact main it was tested on
    (the newest main its branch contains), records the pending land, and tells every other topic
    with a pending land that main is frozen for this one: lands go one at a time, in the order the
    owner clicks, and nobody re-merges main for it.
  - `pal land` reads that record. If main moved since the tested one, it compares the files the new
    main commits touched with the branch's own files. No file in common and a clean merge: it lands
    with a merge commit after rerunning only the tests that cover the branch's files, on the merged
    tree. A file in common: it refuses, names the files, and the topic re-merges main and reruns
    the full suite (that's the case where the tests could really differ).
  - A land that reran only targeted tests leaves main owing ONE full suite, recorded here and run
    before the next install (`pal landing owed`, then `pal landing owed --clear` once it passed).
    Two lands in a row on a moving main cost one full suite, not three.

Stored in data/crew-landing.json: {"pending": {"Pal#topic": {...}}, "owed": {repo: {...}}}.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from crewlib import DATA, CrewError, load_json, save_json, locked

STORE = DATA / "crew-landing.json"
SUITE_TIMEOUT = 1800


def load():
    d = load_json(STORE, {})
    return {"pending": d.get("pending") or {}, "owed": d.get("owed") or {}}


def save(d):
    save_json(STORE, d)


def _git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise CrewError(f"git {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip() if r.returncode == 0 else None


def changed_files(repo, a, b):
    """Files that differ between two commits (renames count both names)."""
    out = _git(repo, "diff", "--name-only", "--no-renames", a, b) or ""
    return sorted({l for l in out.splitlines() if l})


def own_files(repo, base, tip):
    """The branch's own files: what it changed since it last met `base` (main)."""
    mb = _git(repo, "merge-base", base, tip)
    return changed_files(repo, mb, tip), mb


def tested_main(repo, target, tip):
    """The main a branch was tested on: the newest commit of `target` its tip contains."""
    return _git(repo, "merge-base", target, tip)


def moved(repo, tested_on, now):
    """How main moved since `tested_on`: (commit count, files those commits touched). (0, []) if it didn't."""
    if now.startswith(tested_on) or tested_on.startswith(now):
        return 0, []
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", tested_on, now], capture_output=True).returncode != 0:
        raise CrewError(f"main isn't a descendant of {tested_on[:7]} any more (rewound or rewritten); "
                        "re-merge main and rerun the full suite")
    n = int(_git(repo, "rev-list", "--count", f"{tested_on}..{now}") or 0)
    return n, changed_files(repo, tested_on, now)


# ── which tests cover a file ─────────────────────────────────────────────────────────────────────────

def _test_files(tree):
    d = Path(tree) / "tests"
    return sorted(p for p in d.glob("test_*") if p.suffix in (".py", ".mjs")) if d.is_dir() else []


def _needles(path):
    """What a test that covers `path` would mention."""
    p = Path(path)
    parts = p.parts
    if parts[:1] == ("bin",):
        stem = p.stem if p.suffix == ".py" else p.name
        return [stem]                                   # crewupdate, crewguard, crew, crewd, crew-hook …
    if parts[:1] == ("lib",):
        return [p.name, f"lib/{p.name}"]                # crew.js, pets.js
    if parts[:1] == ("mods",) and len(parts) > 1:
        return [parts[1]]                               # crew-status, crew-update …
    if p.name in ("install.sh", "install-hooks.py", "release"):
        return [p.name, p.stem]
    if parts[:1] in (("god",), ("layouts",), ("systemd",)):
        return [p.name]
    return []                                           # docs, art, notes: no test covers them


def tests_for(tree, files):
    """The test files in `tree` that cover any of `files`: changed tests themselves, and every test
    that mentions a changed file's module, mod or name as a whole word."""
    tests = _test_files(tree)
    hit = set()
    for f in files:
        if f.startswith("tests/") and Path(f).name.startswith("test_"):
            if (Path(tree) / f).exists():
                hit.add(Path(tree) / f)
            continue
        if f.startswith("tests/"):                     # a helper (pals_tmp.py, githelp.py, fixtures): every test may use it
            return tests
        needles = _needles(f)
        if not needles:
            continue
        pat = re.compile("|".join(rf"(?<![\w-]){re.escape(n)}(?![\w-])" for n in needles))
        for t in tests:
            try:
                if pat.search(t.read_text(errors="replace")):
                    hit.add(t)
            except OSError:
                pass
    return sorted(hit)


def _capped(cmd):
    """Under a 2 GB memory cap where systemd can give one (the crew's rule since the 2026-11-10 crash)."""
    probe = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=2G", "true"],
                           capture_output=True) if shutil.which("systemd-run") else None
    if probe is not None and probe.returncode == 0:
        return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "-p", "MemoryMax=2G", "--", *cmd]
    return cmd


def run_tests(tree, tests, timeout=SUITE_TIMEOUT):
    """Run these test files in `tree`. Returns (ok, output tail)."""
    py = [t for t in tests if t.suffix == ".py"]
    mjs = [t for t in tests if t.suffix == ".mjs"]
    scratch = tempfile.mkdtemp(prefix="pl-")          # short: tests make unix sockets under it
    env = {**os.environ, "TMPDIR": scratch}
    out, ok = [], True
    try:
        if py:
            mods = [f"tests.{t.stem}" for t in py]
            r = subprocess.run(_capped([sys.executable, "-m", "unittest", "-q", *mods]), cwd=tree, env=env,
                               capture_output=True, text=True, timeout=timeout)
            out.append((r.stdout + r.stderr).strip())
            ok = ok and r.returncode == 0
        for t in mjs:
            if not shutil.which("node"):
                break
            r = subprocess.run(_capped(["node", str(t)]), cwd=tree, env=env, capture_output=True, text=True, timeout=timeout)
            out.append((r.stdout + r.stderr).strip())
            ok = ok and r.returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
        out.append(f"the tests ran over {timeout // 60} minutes")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return ok, "\n".join(x for x in out if x)[-1500:]


def try_merged(repo, old, tip, files):
    """Make the merge of `tip` into main `old` (no branch moves), check it out in a throwaway worktree,
    and run the tests that cover `files` there. Returns (ok, ran: [test paths], output)."""
    r = subprocess.run(["git", "-C", str(repo), "merge-tree", "--write-tree", old, tip], capture_output=True, text=True)
    if r.returncode == 1:
        return False, [], "the merge conflicts"
    if r.returncode != 0:
        raise CrewError(f"couldn't make the merge: {(r.stderr or r.stdout).strip()[-300:]}")
    tree = r.stdout.split()[0]
    commit = _git(repo, "commit-tree", tree, "-p", old, "-p", tip, "-m", "pal land: trial merge")
    where = Path(tempfile.mkdtemp(prefix="pal-land-")) / "t"
    try:
        _git(repo, "worktree", "add", "-q", "--detach", str(where), commit)
        tests = tests_for(where, files)
        if not tests:
            return True, [], "no test covers these files"
        ok, out = run_tests(where, tests)
        return ok, [str(t.relative_to(where)) for t in tests], out
    finally:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(where)], capture_output=True)
        shutil.rmtree(where.parent, ignore_errors=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)


# ── pending lands and the owed suite ─────────────────────────────────────────────────────────────────

def add_pending(key, rec):
    with locked("landing"):
        d = load()
        d["pending"][key] = {**rec, "asked": int(time.time() * 1000)}
        save(d)
    return d


def pending_for(key, tip):
    """The pending land of this topic at this commit (a branch that moved since its ask has none)."""
    rec = load()["pending"].get(key)
    return rec if rec and tip and (tip.startswith(rec.get("tip", "-")) or rec.get("tip", "-").startswith(tip)) else None


def drop_pending(key):
    with locked("landing"):
        d = load()
        d["pending"].pop(key, None)
        save(d)


def owe(repo, main, since, rerun, topic):
    """main owes one full suite (a land reran only targeted tests on it)."""
    with locked("landing"):
        d = load()
        cur = d["owed"].get(str(repo)) or {"since": since, "topics": [], "rerun": []}
        cur.update(main=main, at=int(time.time() * 1000))
        cur["topics"] = cur["topics"] + [topic]
        cur["rerun"] = sorted(set(cur["rerun"]) | set(rerun))
        d["owed"][str(repo)] = cur
        save(d)
    return cur


def clear_owed(repo=None):
    with locked("landing"):
        d = load()
        gone = list(d["owed"]) if repo is None else [k for k in d["owed"] if k == str(repo)]
        for k in gone:
            d["owed"].pop(k, None)
        save(d)
    return gone
