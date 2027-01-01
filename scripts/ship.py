#!/usr/bin/env python3
"""Push with a version bump: every push gets the next patch version (0.1.0 -> 0.1.1).

    scripts/ship.py                  # bump patch, commit "Version X.Y.Z", push, build local .deb
    scripts/ship.py minor            # 0.1.4 -> 0.2.0, then push
    scripts/ship.py major            # 0.2.3 -> 1.0.0, then push
    scripts/ship.py 2.0.0            # set an exact version, then push
    scripts/ship.py major --no-push  # bump and commit only
    scripts/ship.py --no-build       # skip building the local .deb after push
    scripts/ship.py --release        # bump, push, then tag vX.Y.Z and push the tag
    scripts/ship.py --dry-run        # show what would happen

The version lives only in src/<package>/__init__.py (__version__); pyproject.toml reads it
(dynamic = ["version"], [tool.hatch.version]). Plain pushes create no tag. --release also tags
the pushed commit vX.Y.Z (annotated), which starts the release build (a draft GitHub
release); with nothing new to push it tags the current version if that tag is missing. Commit
your work first; the bump commit only contains the version file. If a push fails, running this
again reuses the bump commit instead of bumping twice. Standard library only; no sudo, no
network except `git push`.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
PARTS = ("patch", "minor", "major")


class ShipError(Exception):
    pass


def bumped(version: str, part: str) -> str:
    """The next version: `part` is patch/minor/major, or an exact X.Y.Z (must be higher)."""
    m = SEMVER.match(version)
    if not m:
        raise ShipError(f"current version {version!r} is not X.Y.Z")
    major, minor, patch = map(int, m.groups())
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "major":
        return f"{major + 1}.0.0"
    exact = SEMVER.match(part)
    if not exact:
        raise ShipError(f"expected patch, minor, major or X.Y.Z, got {part!r}")
    if tuple(map(int, exact.groups())) <= (major, minor, patch):
        raise ShipError(f"{part} is not higher than the current version {version}")
    return part


def version_file(root: Path) -> Path:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if "version" in project:
        raise ShipError('pyproject.toml sets version: use dynamic = ["version"] instead')
    return root / "src" / project["name"].replace("-", "_") / "__init__.py"


def read_version(root: Path) -> str:
    init = version_file(root)
    m = re.search(r'^__version__ = "([^"]+)"$', init.read_text(encoding="utf-8"), re.M)
    if not m:
        raise ShipError(f"no __version__ in {init.relative_to(root)}")
    return m.group(1)


def _replace_once(path: Path, pattern: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    out, n = re.subn(pattern, new, text, count=1, flags=re.M)
    if n != 1:
        raise ShipError(f"version line not found in {path.name}")
    path.write_text(out, encoding="utf-8")


def write_version(root: Path, old: str, new: str) -> None:
    init = version_file(root)
    _replace_once(init, rf'^__version__ = "{re.escape(old)}"$', f'__version__ = "{new}"')


def git(root: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)  # noqa: S603, S607
    if check and res.returncode != 0:
        raise ShipError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout.strip() if res.returncode == 0 else ""


def _deb_builder(root: Path) -> Path | None:
    """Path to packaging/linux/build_deb.py when this machine can build a .deb, else None."""
    script = root / "packaging" / "linux" / "build_deb.py"
    if sys.platform == "linux" and script.is_file() and shutil.which("dpkg-deb"):
        return script
    return None


def _build_deb(root: Path, script: Path, version: str) -> str:
    """Run build_deb.py with the repo venv (if present) and return its output line."""
    venv_py = root / ".venv" / "bin" / "python"
    python = str(venv_py) if venv_py.is_file() else sys.executable
    res = subprocess.run(  # noqa: S603 - repo build script
        [python, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip()
        raise ShipError(f"pushed version {version}, but local .deb build failed:\n{detail}")
    lines = res.stdout.strip().splitlines()
    return lines[-1] if lines else f"dist/somaari-disk_{version}_all.deb"


def ship(
    root: Path,
    part: str = "patch",
    push: bool = True,
    dry_run: bool = False,
    release: bool = False,
    build: bool = True,
) -> str:
    """Bump (unless an unpushed bump commit is already on top), commit, push, tag if `release`.

    On Linux, also builds the local .deb via packaging/linux/build_deb.py after pushing unless
    `build=False`. Returns a summary.
    """
    if release and not push:
        raise ShipError("--release needs a push: drop --no-push")
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ShipError(
            "uncommitted changes: commit them first (the bump commit holds only the version)"
        )
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch == "HEAD":
        raise ShipError("detached HEAD: check out a branch first")
    upstream = git(root, "rev-parse", "--abbrev-ref", "@{u}", check=False)
    pending = int(git(root, "rev-list", "--count", f"{upstream}..HEAD")) if upstream else None
    current = read_version(root)
    # A failed push left our bump on top: push it as is (an explicit minor/major still bumps).
    last = git(root, "log", "-1", "--format=%s")
    reuse = part == "patch" and bool(pending) and last == f"Version {current}"
    # Nothing new: a release tags the version already pushed, a plain push does nothing.
    tag_only = pending == 0 and part == "patch" and push
    if tag_only and not release:
        return "Nothing to push: no new commits, so no version bump."
    new = current if reuse or tag_only else bumped(current, part)
    tag = f"v{new}"
    if release and git(root, "tag", "--list", tag):
        raise ShipError(f"tag {tag} already exists")
    builder = _deb_builder(root) if (push and build and not tag_only) else None
    steps = []
    if not tag_only:
        steps.append(
            f"reuse the unpushed bump commit for {current}" if reuse else f"bump {current} -> {new}"
        )
        if push:
            steps.append(
                f"push {branch}" + ("" if upstream else " (and set its upstream to origin)")
            )
    if release:
        steps.append(f"tag {tag} and push the tag")
    if builder is not None:
        steps.append("build local .deb")
    if dry_run:
        return "Would " + ", then ".join(steps) + "."
    if not reuse and not tag_only:
        write_version(root, current, new)
        git(root, "commit", "-m", f"Version {new}", "--", str(version_file(root).relative_to(root)))
    if push and not tag_only:
        git(root, "push", *([] if upstream else ["-u"]), "origin", branch)
    if release:
        git(root, "tag", "-a", tag, "-m", tag)
        git(root, "push", "origin", tag)
    built = _build_deb(root, builder, new) if builder is not None else None
    if release:
        summary = (
            f"Pushed version {new} on {branch} and tag {tag}. When the Release build finishes,"
            f" check the draft and publish it: gh release edit {tag} --draft=false"
        )
    else:
        summary = ("Pushed" if push else "Committed") + f" version {new} on {branch} (no tag)."
    if built is not None:
        summary += f" Built {built}."
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "part", nargs="?", default="patch", help="patch (default), minor, major or X.Y.Z"
    )
    parser.add_argument("--no-push", action="store_true", help="bump and commit only")
    parser.add_argument(
        "--no-build", action="store_true", help="skip building the local .deb after pushing"
    )
    parser.add_argument(
        "--release", action="store_true", help="also tag vX.Y.Z and push the tag (release build)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would happen, change nothing"
    )
    args = parser.parse_args(argv)
    try:
        msg = ship(ROOT, args.part, not args.no_push, args.dry_run, args.release, not args.no_build)
        print(msg)
    except ShipError as e:
        print(f"ship: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
