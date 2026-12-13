#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""XFileConverter development workspace tool.

The workspace is the folder containing this repo; every XFileConverter repo is cloned into it
side by side. Requires git and gh (logged in); new-module/update-template also need copier and uv.

  ./xfcdev.py clone-all [--pull]                  clone every org repo (and fast-forward existing)
  ./xfcdev.py status                              branch / changes / ahead-behind / last tag per repo
  ./xfcdev.py new-module KIND NAME -d "..."       scaffold, create the GitHub repo, push, apply settings
  ./xfcdev.py release REPO VERSION                bump project.version, commit, tag vVERSION, push
  ./xfcdev.py apply-settings (REPO... | --all)    standard GitHub settings and rulesets
  ./xfcdev.py update-template (REPO... | --all)   copier update module repos to the latest template
  ./xfcdev.py dev-root [PATH] [--no-sync]          dev install root linking every local module checkout
  ./xfcdev.py run [-e ENTRY] [--] ARGS...         run an entry point (default entry.cli) from the dev root
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ORG = "XFileConverter"
TEMPLATE = f"gh:{ORG}/xfc-module-template"
WORKSPACE = Path(__file__).resolve().parent.parent

KINDS = ("converter", "format", "entrypoint", "library", "core", "manager")
REPO_PREFIX = {"entrypoint": "xfc-", "converter": "xfc-conv-", "format": "xfc-format-", "library": "xfc-lib-"}
NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
# published with GitHub Pages (built by Actions)
PAGES_REPOS = {"xfc-registry", "xfc-docs", "xfileconverter.github.io", "xfc-distribution"}
DEV_ROOT = WORKSPACE / ".xfc-root"
# Must match xfc_core.boot.SHIM: puts the given core src on sys.path and runs its boot.
BOOT_SHIM = "import sys;sys.path.insert(0,sys.argv.pop(1));from xfc_core.boot import main;main()"
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:(a|b|rc)(0|[1-9]\d*))?$")

# Rulesets applied to every repo. RepositoryRole 5 = admin, OrganizationAdmin 1 = org owners.
_ADMINS = [
    {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"},
    {"actor_id": 1, "actor_type": "OrganizationAdmin", "bypass_mode": "always"},
]
RULESETS = [
    {
        "name": "protect-main",
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}],
    },
    {
        # A pushed vX.Y.Z tag publishes an update to every user: only admins may create/move/delete them.
        "name": "protect-release-tags",
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": _ADMINS,
        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
    },
]

# Extra rulesets for specific repos. xfc-bot can write to xfc-registry; requiring pull requests on
# main means even a leaked bot key can only propose registry changes, never merge them.
REPO_RULESETS = {
    "xfc-registry": [
        {
            "name": "require-pull-request",
            "target": "branch",
            "enforcement": "active",
            "bypass_actors": _ADMINS,
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "rules": [
                {
                    "type": "pull_request",
                    "parameters": {
                        "required_approving_review_count": 0,
                        "dismiss_stale_reviews_on_push": False,
                        "require_code_owner_review": False,
                        "require_last_push_approval": False,
                        "required_review_thread_resolution": False,
                    },
                }
            ],
        }
    ],
}


# --------------------------------------------------------------------------- helpers


def info(msg: str) -> None:
    print(f"\033[1m==>\033[0m {msg}")


def warn(msg: str) -> None:
    print(f"\033[33mwarning:\033[0m {msg}", file=sys.stderr)


def die(msg: str) -> None:
    print(f"\033[31merror:\033[0m {msg}", file=sys.stderr)
    raise SystemExit(1)


def run(
    *cmd: str, cwd: Path | None = None, check: bool = True, capture: bool = False, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(cmd, cwd=cwd, text=True, input=stdin, capture_output=capture or stdin is not None)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() if (capture or stdin) else ""
        die(f"command failed: {' '.join(cmd)}" + (f"\n{detail}" if detail else ""))
    return result


def out(*cmd: str, cwd: Path | None = None) -> str:
    return run(*cmd, cwd=cwd, capture=True).stdout.strip()


def gh_api(path: str, method: str = "GET", body: dict | None = None, check: bool = True):
    cmd = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    if body is not None:
        cmd += ["--input", "-"]
    result = run(*cmd, check=check, capture=True, stdin=json.dumps(body) if body is not None else None)
    if result.returncode != 0:
        return None
    return json.loads(result.stdout) if result.stdout.strip() else {}


def require(*tools: str) -> None:
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        die(f"missing tools: {', '.join(missing)}")


def repo_name(kind: str, name: str) -> str:
    return f"xfc-{kind}" if kind in ("core", "manager") else REPO_PREFIX[kind] + name


def local_repos() -> list[Path]:
    return sorted(p for p in WORKSPACE.iterdir() if (p / ".git").exists())


def module_kind(repo: str) -> str | None:
    """Kind from [tool.xfc] of the local clone, or of the remote default branch; None = not a module."""
    path = WORKSPACE / repo / "pyproject.toml"
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        data = gh_api(f"repos/{ORG}/{repo}/contents/pyproject.toml", check=False)
        if not data or "content" not in data:
            return None
        text = base64.b64decode(data["content"]).decode()
    try:
        return tomllib.loads(text).get("tool", {}).get("xfc", {}).get("kind")
    except tomllib.TOMLDecodeError:
        return None


# --------------------------------------------------------------------------- commands


def cmd_clone_all(args: argparse.Namespace) -> None:
    require("git", "gh")
    repos = json.loads(out("gh", "repo", "list", ORG, "--limit", "500", "--json", "name,isArchived"))
    for repo in sorted(r["name"] for r in repos if not r["isArchived"]):
        dest = WORKSPACE / repo
        if dest.exists():
            if args.pull and (dest / ".git").exists():
                info(f"pull {repo}")
                run("git", "pull", "--ff-only", cwd=dest, check=False)
            continue
        info(f"clone {repo}")
        run("gh", "repo", "clone", f"{ORG}/{repo}", str(dest))


def cmd_status(args: argparse.Namespace) -> None:
    require("git")
    rows = [("repo", "branch", "changes", "ahead/behind", "last tag")]
    for path in local_repos():

        def git(*a: str, path: Path = path) -> str:
            return run("git", *a, cwd=path, check=False, capture=True).stdout.strip()

        branch = git("branch", "--show-current") or "(detached)"
        changes = len([line for line in git("status", "--porcelain").splitlines() if line])
        counts = git("rev-list", "--left-right", "--count", "@{u}...HEAD").split()
        ab = f"+{counts[1]}/-{counts[0]}" if len(counts) == 2 else "no upstream"
        tag = git("describe", "--tags", "--abbrev=0") or "-"
        rows.append((path.name, branch, str(changes) if changes else "clean", ab, tag))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)))


def cmd_new_module(args: argparse.Namespace) -> None:
    require("git", "gh", "copier", "uv")
    kind, name = args.kind, args.name
    if kind in ("core", "manager"):
        name = kind
    elif not name or not NAME_RE.match(name):
        die("NAME must be lowercase letters/digits separated by single dashes, e.g. 'pillow'")
    repo = repo_name(kind, name)
    dest = WORKSPACE / repo
    if dest.exists() and any(p.name != ".git" for p in dest.iterdir()):
        die(f"{dest} already exists and is not empty")

    source = TEMPLATE
    if args.local_template:
        source = str(WORKSPACE / "xfc-module-template")
        warn("using the local template: `copier update` will later look for it at this path")
    data = ["--data", f"kind={kind}", "--data", f"description={args.description}", "--data", f"license={args.license}"]
    if kind not in ("core", "manager"):
        data += ["--data", f"name={name}"]
    info(f"render {repo} from {source}")
    run("copier", "copy", "--defaults", *data, source, str(dest))

    if not (dest / ".git").exists():
        run("git", "init", "-b", "main", cwd=dest)
    info("uv lock")
    if run("uv", "lock", cwd=dest, check=False).returncode != 0:
        warn("uv lock failed (does xfc-core exist yet?); commit uv.lock later")
    run("git", "add", "-A", cwd=dest)
    run("git", "commit", "-q", "-m", "Initial scaffold from xfc-module-template", cwd=dest)

    if args.no_publish:
        info(f"created {dest} (not published)")
        return
    exists = run("gh", "repo", "view", f"{ORG}/{repo}", "--json", "name", check=False, capture=True).returncode == 0
    if exists:
        info(f"push to existing {ORG}/{repo}")
        if run("git", "remote", "get-url", "origin", cwd=dest, check=False, capture=True).returncode != 0:
            run("git", "remote", "add", "origin", f"https://github.com/{ORG}/{repo}.git", cwd=dest)
        run("git", "push", "-u", "origin", "main", cwd=dest)
    else:
        info(f"create {ORG}/{repo}")
        run(
            "gh",
            "repo",
            "create",
            f"{ORG}/{repo}",
            "--public",
            "--source",
            str(dest),
            "--push",
            "--description",
            args.description,
        )
    apply_settings(repo)
    module_id = (
        f"xfc.{kind}"
        if kind in ("core", "manager")
        else {"entrypoint": "entry", "converter": "conv", "format": "fmt", "library": "lib"}[kind] + f".{name}"
    )
    print(
        f"\nDone. To make it installable, register it: add xfc-registry/modules/{module_id}.toml "
        f"or open https://github.com/{ORG}/xfc-registry/issues/new?template=register-module.yml"
    )


def cmd_release(args: argparse.Namespace) -> None:
    require("git")
    path = WORKSPACE / args.repo
    pyproject = path / "pyproject.toml"
    if not pyproject.is_file():
        die(f"{pyproject} not found")
    if not VERSION_RE.match(args.version):
        die("VERSION must be MAJOR.MINOR.PATCH, optionally with a1/b1/rc1")
    new = version_key(args.version)
    tag = f"v{args.version}"
    if out("git", "status", "--porcelain", cwd=path):
        die(f"{args.repo} has uncommitted changes")
    if out("git", "branch", "--show-current", cwd=path) != "main":
        die(f"{args.repo} is not on main")
    run("git", "fetch", "-q", "--tags", "origin", cwd=path)
    if out("git", "rev-list", "--count", "HEAD..@{u}", cwd=path) != "0":
        die(f"{args.repo} is behind origin/main; pull first")
    if (
        run("git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}", cwd=path, check=False, capture=True).returncode
        == 0
    ):
        die(f"tag {tag} already exists")

    text = pyproject.read_text(encoding="utf-8")
    current = tomllib.loads(text).get("project", {}).get("version", "")
    if VERSION_RE.match(current) and new < version_key(current):
        die(f"{args.version} is lower than the current version {current}")
    if VERSION_RE.match(current) and new[0] > version_key(current)[0] and not args.allow_major:
        die(f"{args.version} is a new major version (current {current}): pass --allow-major to release it")
    tags = [t for t in out("git", "tag", "--list", "v*", cwd=path).split() if VERSION_RE.match(t[1:])]
    latest = max(tags, key=lambda t: version_key(t[1:]), default=None)
    if latest and new <= version_key(latest[1:]):
        die(f"{args.version} is not higher than the latest release {latest}")
    validate_manifest(path, args.repo)  # before touching anything

    new_text, n = re.subn(r'(?m)^version = "[^"]*"', f'version = "{args.version}"', text, count=1)
    if n != 1:
        die('no `version = "..."` line found in pyproject.toml')
    lock = path / "uv.lock"
    lock_before = lock.read_bytes() if lock.is_file() else None
    pyproject.write_text(new_text, encoding="utf-8")
    try:
        if lock_before is not None:
            run("uv", "lock", "-q", cwd=path)
        validate_manifest(path, args.repo)
    except BaseException:  # die() (SystemExit), Ctrl+C…: put the files back as they were
        pyproject.write_text(text, encoding="utf-8")
        if lock_before is not None:
            lock.write_bytes(lock_before)
        warn(f"{args.repo}: release aborted, version change undone")
        raise

    # uv.lock is committed with the version unless the repo ignores it
    ignored = run("git", "check-ignore", "-q", "uv.lock", cwd=path, check=False).returncode == 0
    run("git", "add", "pyproject.toml", *(["uv.lock"] if lock_before is not None and not ignored else []), cwd=path)
    if out("git", "status", "--porcelain", cwd=path):
        run("git", "commit", "-q", "-m", f"Release {tag}", cwd=path)
    else:
        info(f"version is already {args.version}: tagging the current commit")
    run("git", "tag", "-a", tag, "-m", f"Release {tag}", cwd=path)
    info(f"tagged {tag}")
    if args.no_push:
        print(f"push with: git -C {path} push --atomic origin main {tag}")
        return
    if not args.yes and input(f"Push main and {tag} to origin (publishes the release)? [y/N] ").lower() != "y":
        print(f"not pushed; push with: git -C {path} push --atomic origin main {tag}")
        return
    run("git", "push", "--atomic", "origin", "main", tag, cwd=path)
    info(f"pushed; follow the release at https://github.com/{ORG}/{args.repo}/actions")


def version_key(version: str) -> tuple[int, ...]:
    """Sort key of a VERSION_RE version: 1.0.0a1 < 1.0.0b1 < 1.0.0rc1 < 1.0.0."""
    m = VERSION_RE.match(version)
    if not m:
        raise ValueError(version)
    pre = ({"a": 0, "b": 1, "rc": 2}[m.group(4)], int(m.group(5))) if m.group(4) else (3, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), *pre)


def validate_manifest(path: Path, repo: str) -> None:
    core = WORKSPACE / "xfc-core"
    if (core / "src" / "xfc_core" / "manifest.py").is_file():  # core owns the manifest rules
        validate = ["python", "-m", "xfc_core.manifest", "validate", str(path), "--repo", repo]
        run("uv", "run", "-q", "--no-project", "--with", str(core), *validate)
    else:
        info("xfc-core is not cloned in the workspace: manifest not validated (CI will)")


def apply_settings(repo: str) -> None:
    full = f"{ORG}/{repo}"
    kind = module_kind(repo)
    info(f"settings for {full}" + (f" (module: {kind})" if kind else ""))
    edit = [
        "gh",
        "repo",
        "edit",
        full,
        "--enable-wiki=false",
        "--enable-projects=false",
        "--delete-branch-on-merge",
        "--allow-update-branch",
    ]
    if kind:
        edit += ["--add-topic", "xfc-module", "--add-topic", f"xfc-{kind}"]
    if repo == "xfc-module-template":
        edit += ["--template"]
    run(*edit)

    existing = {r["name"]: r["id"] for r in gh_api(f"repos/{full}/rulesets") or []}
    for ruleset in RULESETS + REPO_RULESETS.get(repo, []):
        if ruleset["name"] in existing:
            gh_api(f"repos/{full}/rulesets/{existing[ruleset['name']]}", "PUT", ruleset)
        else:
            gh_api(f"repos/{full}/rulesets", "POST", ruleset)

    if gh_api(f"repos/{full}/private-vulnerability-reporting", "PUT", check=False) is None:
        warn(f"{repo}: could not enable private vulnerability reporting")
    if gh_api(f"repos/{full}/immutable-releases", "PUT", check=False) is None:
        warn(f"{repo}: could not enable immutable releases via the API; enable it in Settings → General → Releases")

    if repo == "xfc-registry":
        run(
            "gh",
            "label",
            "create",
            "registry-request",
            "--repo",
            full,
            "--force",
            "--color",
            "2f6fdb",
            "--description",
            "Request to add or change a registry entry",
        )
    if repo in PAGES_REPOS:
        # Pages built by a workflow (build_type=workflow); POST creates, PUT updates an existing site
        if gh_api(f"repos/{full}/pages", "POST", {"build_type": "workflow"}, check=False) is None:
            if gh_api(f"repos/{full}/pages", "PUT", {"build_type": "workflow"}, check=False) is None:
                warn(f"{repo}: could not enable GitHub Pages; set Settings → Pages → Source to 'GitHub Actions'")


def cmd_apply_settings(args: argparse.Namespace) -> None:
    require("gh")
    if args.all:
        repos = [
            r["name"]
            for r in json.loads(out("gh", "repo", "list", ORG, "--limit", "500", "--json", "name,isArchived"))
            if not r["isArchived"]
        ]
    elif args.repos:
        repos = args.repos
    else:
        die("give repo names or --all")
    for repo in sorted(repos):
        apply_settings(repo)


def cmd_update_template(args: argparse.Namespace) -> None:
    require("git", "copier")
    if args.all:
        paths = [p for p in local_repos() if (p / ".copier-answers.yml").is_file()]
    else:
        paths = [WORKSPACE / r for r in args.repos]
        for path in paths:
            if not (path / ".git").exists():
                die(f"{path.name}: no such repo in the workspace ({WORKSPACE})")
            if not (path / ".copier-answers.yml").is_file():
                die(f"{path.name}: no .copier-answers.yml (not made from the template)")
    if not paths:
        die("give repo names or --all")
    updated, failed = [], []
    for path in paths:
        if out("git", "status", "--porcelain", cwd=path):
            warn(f"{path.name}: uncommitted changes, skipped")
            continue
        info(f"copier update {path.name}")
        if run("copier", "update", "--defaults", cwd=path, check=False).returncode == 0:
            updated.append(path.name)
        else:
            failed.append(path.name)
            warn(f"{path.name}: copier update failed (see above); check `git -C {path} status`")
    if updated:
        print(
            f"Updated {', '.join(updated)}. Review the changes (git diff, *.rej files), then commit them in each repo."
        )
    if failed:
        die(f"copier update failed in: {', '.join(failed)}")


def local_modules() -> list[tuple[Path, dict, dict]]:
    """(path, [project], [tool.xfc]) of every local checkout that is an XFC module."""
    found = []
    for path in local_repos():
        pyproject = path / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            warn(f"{path.name}: invalid pyproject.toml, skipped")
            continue
        xfc = data.get("tool", {}).get("xfc")
        if isinstance(xfc, dict) and "id" in xfc:
            found.append((path, data.get("project", {}), xfc))
    return found


def cmd_dev_root(args: argparse.Namespace) -> None:
    root = Path(args.path).resolve() if args.path else DEV_ROOT
    modules = {}
    for path, project, xfc in local_modules():
        rel = Path(os.path.relpath(path, root)).as_posix()
        modules[xfc["id"]] = {
            "active": {"version": project["version"], "source": "path", "path": rel},
            "staged": None,
        }
        if not args.no_sync and xfc["kind"] not in ("core", "manager"):
            require("uv")
            info(f"uv sync {path.name}")
            if run("uv", "sync", "--quiet", cwd=path, check=False).returncode != 0:
                warn(f"uv sync failed in {path.name}; its packages may be missing")
    if "xfc.core" not in modules:
        die("xfc-core is not cloned in the workspace (./xfcdev.py clone-all)")
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    installed = {"schema": 1, "root": str(root), "modules": dict(sorted(modules.items()))}
    (state / "installed.json").write_text(json.dumps(installed, indent=2) + "\n", encoding="utf-8")
    info(f"dev root {root}: {', '.join(sorted(modules))}")
    print(f"Run the CLI with: ./xfcdev.py run -- ARGS   (XFC_ROOT={root})")


def cmd_run(args: argparse.Namespace) -> None:
    require("uv")
    root = Path(args.root).resolve() if args.root else DEV_ROOT
    try:
        installed = json.loads((root / "state" / "installed.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"no dev root at {root} (create it: ./xfcdev.py dev-root)")
    modules = installed["modules"]
    if args.entry not in modules:
        die(f"{args.entry} is not in the dev root ({', '.join(sorted(modules))})")
    core = (root / modules["xfc.core"]["active"]["path"]).resolve()
    entry = (root / modules[args.entry]["active"]["path"]).resolve()
    # the interpreter uv would use for the entry module (its .python-version), never a venv's
    python = out("uv", "python", "find", "--system", cwd=entry) or die("no Python found")
    version = modules[args.entry]["active"]["version"]
    cmd = [python, "-I", "-c", BOOT_SHIM, str(core / "src"), "entry", f"{args.entry}@{version}"]
    extra = args.args[1:] if args.args[:1] == ["--"] else args.args
    env = {**os.environ, "XFC_ROOT": str(root)}
    env.pop("XFC_SNAPSHOT", None)
    raise SystemExit(subprocess.run([*cmd, "--", *extra], env=env).returncode)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("clone-all", help="clone all repos of the org into the workspace")
    p.add_argument("--pull", action="store_true", help="also fast-forward repos that already exist")
    p.set_defaults(func=cmd_clone_all)

    p = sub.add_parser("status", help="overview of all local repos")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("new-module", help="scaffold and publish a new module repo")
    p.add_argument("kind", choices=KINDS)
    p.add_argument("name", nargs="?", help="short name, e.g. 'pillow' (not needed for core/manager)")
    p.add_argument("-d", "--description", required=True)
    p.add_argument("--license", default="MIT")
    p.add_argument("--local-template", action="store_true", help="use ../xfc-module-template instead of GitHub")
    p.add_argument("--no-publish", action="store_true", help="only create it locally")
    p.set_defaults(func=cmd_new_module)

    p = sub.add_parser("release", help="bump version, commit, tag and push")
    p.add_argument("repo")
    p.add_argument("version", help="e.g. 0.2.0 or 0.3.0rc1")
    p.add_argument("--no-push", action="store_true")
    p.add_argument("--allow-major", action="store_true", help="allow a new major version (e.g. 1.x → 2.0.0)")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask before pushing")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("apply-settings", help="apply standard GitHub settings and rulesets")
    p.add_argument("repos", nargs="*")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_apply_settings)

    p = sub.add_parser("update-template", help="copier update module repos")
    p.add_argument("repos", nargs="*")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_update_template)

    p = sub.add_parser("dev-root", help="dev install root linking every local module checkout")
    p.add_argument("path", nargs="?", help=f"default: {DEV_ROOT}")
    p.add_argument("--no-sync", action="store_true", help="don't run uv sync in the module repos")
    p.set_defaults(func=cmd_dev_root)

    p = sub.add_parser("run", help="run an entry point from the dev root")
    p.add_argument("-e", "--entry", default="entry.cli", help="entry point module (default: entry.cli)")
    p.add_argument("args", nargs=argparse.REMAINDER, help="arguments for the entry point")
    p.add_argument("--root", help=f"dev root (default: {DEV_ROOT})")
    p.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
