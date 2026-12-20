"""Find the installed Claude Code native binary.

Only the native build is supported. The npm package no longer ships ``cli.js``
-- it is a thin wrapper that downloads the native binary -- so there is nothing
to patch in a node_modules tree anymore.
"""

from __future__ import annotations

import plistlib
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from .bun.macho import app_bundle

_VERSION_DIR = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def _version_sort_key(path: Path) -> tuple[int, int, int]:
    """Sort key so 2.1.216 ranks above 2.1.9 (lexicographic order would not)."""
    match = _VERSION_DIR.match(path.name)
    if match is None:
        return (-1, -1, -1)
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch))


@dataclass(slots=True)
class Installation:
    """A resolved Claude install.

    ``launcher`` is what the user runs (often a symlink); ``binary`` is the real
    file we patch. When Claude is installed the canonical way they differ, and
    patching ``binary`` in place means the launcher keeps working.
    """

    launcher: Path
    binary: Path
    version: str | None

    @property
    def is_symlinked(self) -> bool:
        return self.launcher != self.binary


def _version_of(binary: Path) -> str | None:
    name = binary.name
    if _VERSION_DIR.match(name):
        return name
    app = app_bundle(binary)
    if app is None:
        return None
    try:
        with open(app / "Contents" / "Info.plist", "rb") as handle:
            version = plistlib.load(handle).get("CFBundleShortVersionString")
    except (OSError, plistlib.InvalidFileException):
        return None
    return version if isinstance(version, str) and _VERSION_DIR.match(version) else None


def _candidates() -> list[Path]:
    home = Path.home()
    found: list[Path] = []

    on_path = shutil.which("claude")
    if on_path:
        found.append(Path(on_path))

    # The default native install location, newest version first.
    versions = home / ".local" / "share" / "claude" / "versions"
    if versions.is_dir():
        found.extend(sorted(versions.iterdir(), key=_version_sort_key, reverse=True))

    for extra in (home / ".local" / "bin" / "claude", home / "bin" / "claude"):
        if extra.exists():
            found.append(extra)

    return found


def _resolve(path: Path) -> Installation | None:
    if not path.exists():
        return None
    real = path.resolve()
    if not real.is_file():
        return None
    return Installation(launcher=path, binary=real, version=_version_of(real))


def _is_native(binary: Path) -> bool:
    """Is this file one of the containers we can actually open?"""
    from .bun import BunError, container

    try:
        container.detect(str(binary))
    except (BunError, OSError):
        return False
    return True


def find() -> Installation | None:
    """The installed Claude -- preferring one we can actually read.

    Candidate order still decides; being a native container is only the
    tie-break. A ``claude`` on PATH that is *not* the native build -- the npm
    wrapper, a shim, a stale script -- would otherwise shadow the real binaries
    sitting one candidate later and turn every command into "reinstall the
    native build" while it is already installed.

    When nothing is native the first resolvable candidate is returned anyway, so
    the container layer gets to say precisely what the file is instead of this
    reporting nothing found at all.
    """
    on_path = shutil.which("claude")
    wrapper = Path(on_path) if on_path else None
    fallback: Installation | None = None
    seen: set[Path] = set()
    for candidate in _candidates():
        try:
            real = candidate.resolve()
        except OSError:
            continue
        if real in seen:
            continue
        seen.add(real)
        install = _resolve(candidate)
        if install is None:
            continue
        if _is_native(install.binary):
            # A `claude` on PATH that is not itself native -- a launcher script
            # pinning a version -- is still what the user runs, so when the
            # native binary was found elsewhere (the newest under versions/) that
            # wrapper is kept as the launcher. Otherwise the binary has
            # launcher==binary, `is_symlinked` is False, and the CLI's launcher
            # line -- the one fact that would explain why a different version is
            # patched than the one being run -- stays silent.
            if wrapper is not None and candidate != wrapper:
                install = replace(install, launcher=wrapper)
            return install
        fallback = fallback or install
    return fallback


def find_or_raise() -> Installation:
    install = find()
    if install is None:
        raise FileNotFoundError(
            "Could not find a Claude Code install. Install the native build with:\n"
            "  curl -fsSL https://claude.ai/install.sh | bash"
        )
    return install
