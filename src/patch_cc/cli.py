"""The commands: ``apply``, ``restore`` and ``hook`` for users, ``doctor`` and
``extract`` for maintenance. Bare ``patch-cc`` is the interactive menu.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

from rich.markup import escape

from . import cache, locate, patcher
from .bun import Bundle, BunError, macho
from .patches import Options, Outcome, validate_models
from .syntax import SyntaxGateError
from .ui import (
    MARKS,
    applied_value,
    console,
    endpoint_note,
    err,
    findings,
    heading,
    ok,
    verdicts,
    warn,
)


def _saved(installed: Bundle) -> cache.Selection:
    """The selection ``apply`` bakes, read exactly as the menu reads it."""
    selection, note = cache.seed(patcher.read_manifest(installed))
    if note is not None:
        err(f"{note} Fix it, delete it, or choose again in the menu.")
        raise SystemExit(2)
    if selection.dropped_patches:
        warn(
            "saved selection names patch id(s) this patch-cc does not have, "
            "skipped: " + ", ".join(selection.dropped_patches)
        )
    return selection


def _for_build(selection: cache.Selection, bundle: Bundle) -> tuple[list[str], Options]:
    active = selection.active()
    selected, options = active.patches, active.options
    if "custom-models" in selected:
        options.custom_models = validate_models(bundle, options.custom_models)
        if not options.endpoint:
            raise ValueError(
                "saved custom models need an endpoint; set one in the menu"
            )
    return selected, options


def _print_findings(outcome: Outcome) -> None:
    for style, text in findings(outcome):
        console.print(f"      [{style}]· {escape(text)}[/{style}]")


def _print_report(report: patcher.PatchReport) -> None:
    options = report.options
    heading("Patch results")
    for patch, outcome in report.results:
        mark, colour = MARKS[outcome.health]
        detail = ""
        if value := applied_value(patch, outcome, options):
            detail = f"  [dim]→ {escape(value)}[/dim]"
        console.print(f"  [{colour}]{mark}[/{colour}] {patch.title:28s}{detail}")
        _print_findings(outcome)

    if report.output is None:
        console.print()
        err("No patch applied; the binary was left untouched.")
        return

    grown = (report.patched_size - report.original_size) / 1e6
    console.print()
    ok(f"Wrote {report.output}  ({report.patched_size / 1e6:.0f} MB, {grown:+.1f} MB)")
    if report.backup:
        console.print(f"  [dim]backup: {report.backup}[/dim]")
    if "custom-models" in report.landed_ids:
        style, note = endpoint_note(options.endpoint)
        console.print(f"  [{style}]endpoint: {note}[/{style}]")
    if report.regressions:
        warn(
            f"{len(report.regressions)} patch(es) failed and were left out: "
            + ", ".join(p.id for p in report.regressions)
        )


def cmd_apply(args) -> int:
    install = locate.find_or_raise()
    installed, pristine = patcher.read_installation(install)
    selection = _saved(installed)
    selected, options = _for_build(selection, pristine)

    version = install.version or "?"
    name = install.binary.name
    bundled = macho.app_bundle(install.binary) is not None
    where = version if name == version or bundled else f"{version} ({name})"
    heading(f"Patching Claude {where}")
    try:
        report = patcher.patch_installation(install, selected, options, bundle=pristine)
    except patcher.AlreadyPatchedError as exc:
        warn(str(exc))
        return 1
    except (SyntaxGateError, BunError) as exc:
        err(str(exc))
        return 1

    _print_report(report)
    if report.output is not None:
        try:
            cache.save(selection)
        except OSError as exc:
            warn(f"selection not remembered: {exc}")
        console.print("\n[dim]Restart Claude Code for changes to take effect.[/dim]")
    return 0 if report.ok else 1


def _doctor_target(path: str | None) -> tuple[Bundle, str] | None:
    from .bun import container

    if path is not None:
        name = escape(Path(path).name)
        bundle = container.read(path)
        if patcher.is_patched(bundle):
            warn(f"{name} is already patched; nothing clean to test.")
            console.print("  [dim]Point doctor at a pristine binary or backup.[/dim]")
            return None
        return bundle, name

    install = locate.find_or_raise()
    bundle = container.read(str(install.binary))
    label = f"Claude {install.version or '?'}"
    if not patcher.is_patched(bundle):
        return bundle, label

    clean = patcher.existing_backup(install)
    if clean is None:
        warn("Installed binary is already patched and no clean backup exists.")
        console.print("  [dim]Run `patch-cc restore`, or test a pristine binary.[/dim]")
        return None
    return container.read(str(clean)), (
        f"{label}  [dim](installed binary is patched; testing against backup)[/dim]"
    )


def cmd_doctor(args) -> int:
    from . import doctor

    target = _doctor_target(args.path)
    if target is None:
        return 1
    test_bundle, label = target
    saved = cache.load()
    result = doctor.dryrun(test_bundle, saved is not None and saved.show_hidden)
    run = doctor.smoke(test_bundle, result) if result.defect is None else None

    heading(f"Patch health against {label}")
    for patch, outcome in result.results:
        mark, colour = MARKS[outcome.health]
        console.print(f"  [{colour}]{mark}[/{colour}] {patch.id:20s}")
        _print_findings(outcome)

    fmt = "Bun AOT (BUNAOT01)" if result.is_aot else "Bun JS+bytecode"
    agents = ", ".join(f"{a.name}={a.default}" for a in result.agents) or "none found"
    console.print(f"\n  [dim]format:  {fmt}[/dim]")
    console.print(f"  [dim]agents:  {escape(agents)}[/dim]")
    console.print(f"  [dim]models:  {', '.join(result.models)}[/dim]")
    console.print(
        f"  [dim]claimed: {result.claimed_models} built-in Claude ids/aliases[/dim]"
    )

    console.print()
    for style, text in verdicts(result, run):
        if style == "green":
            ok(text)
        elif style == "yellow":
            warn(text)
        else:
            console.print(f"    [{style}]{escape(text)}[/{style}]")
    return 0 if result.clean and (run is None or run.ok) else 1


def cmd_restore(args) -> int:
    install = locate.find_or_raise()
    try:
        restored = patcher.restore(install)
    except FileNotFoundError as exc:
        err(str(exc))
        return 1
    ok(f"Restored {restored} from backup.")
    console.print("[dim]Restart Claude Code for changes to take effect.[/dim]")
    return 0


#: The shell function `hook` prints: `claude update` as itself, then `apply`
#: when it installed a new build. Plain POSIX sh, so one text serves zsh, bash,
#: dash and ksh on macOS and Linux, and a function rather than an alias, so
#: arguments and exit status pass through untouched. A new build is told by
#: ``--version`` changing, never by the words the update prints: those are
#: upstream's to reword, and reading them meant piping the update away from the
#: terminal. The body is a subshell so ``before`` stays its own without
#: ``local``, which POSIX does not define. ``apply`` is run from where this
#: patch-cc came from, at its newest (:func:`_apply_command`), because a new
#: Claude build is exactly when an older patch-cc may not know its shapes.
_HOOK = """\
# patch-cc: after `claude update` installs a new build, re-apply the patches.
claude() (
  case $1 in
    update | upgrade)
      before=$(command claude --version 2>/dev/null)
      command claude "$@" || exit
      [ "$(command claude --version 2>/dev/null)" = "$before" ] ||
        {apply}
      ;;
    *) command claude "$@" ;;
  esac
)
"""


def _apply_command() -> str:
    """The command the hook runs ``apply`` with: the source this patch-cc was
    installed from, at its newest.

    pip and uv record a source that is not an index in ``direct_url.json``
    (PEP 610). A git repository is run with ``uvx --from``, which fetches it
    again on every run, so a fork's newest commit applies rather than the
    release on PyPI, which may lack its patches. A local directory, such as a
    checkout installed editable, runs as it now stands. Anything else came from
    PyPI and runs its newest release.
    """
    try:
        found = json.loads(
            metadata.distribution("patch-cc").read_text("direct_url.json") or "null"
        )
    except (metadata.PackageNotFoundError, ValueError):
        found = None
    url = found.get("url") if isinstance(found, dict) else None
    if isinstance(found, dict) and isinstance(url, str):
        vcs = found.get("vcs_info")
        if isinstance(vcs, dict) and vcs.get("vcs") == "git":
            revision = vcs.get("requested_revision")
            pinned = f"@{revision}" if isinstance(revision, str) and revision else ""
            return f"uvx --from {shlex.quote(f'git+{url}{pinned}')} patch-cc apply"
        parsed = urlparse(url)
        if "dir_info" in found and parsed.scheme == "file":
            path = unquote(parsed.path)
            return f"uv run --project {shlex.quote(path)} patch-cc apply"
    return "uvx patch-cc@latest apply"


def cmd_hook(args) -> int:
    sys.stdout.write(_HOOK.format(apply=_apply_command()))
    return 0


def cmd_extract(args) -> int:
    from .bun import container

    bundle = container.read(args.path)
    if bundle.preload is not None:
        sys.stdout.buffer.write(bundle.preload)
        sys.stdout.buffer.flush()
        return 0
    if bundle.is_aot:
        warn(
            "this build is Bun AOT compiled (no JS source in the binary) "
            "and carries no patch-cc preload."
        )
        return 1
    out: list[bytes] = []
    for mod in bundle.blob.js_modules():
        data = bundle.blob.payload(mod.contents)
        if not data:
            continue
        out.append(f"// ==== patch-cc module {mod.index} ====\n".encode())
        out.append(data)
        out.append(b"\n")
    sys.stdout.buffer.write(b"".join(out))
    sys.stdout.buffer.flush()
    return 0


def cmd_menu(args) -> int:
    from .menu import run_menu

    return run_menu()


_MAIN_EPILOG = """\
Run with no arguments to open the menu: pick patches, configure them, apply.

  patch-cc apply           bake the saved selection into the installed binary
                           (after a Claude update, this is all you need)
  patch-cc restore         put the original binary back from backup
  patch-cc hook            print a shell function that applies after `claude update`

maintenance:
  patch-cc doctor [PATH]   check every patch against a clean build, bake and boot it
  patch-cc extract PATH    dump the embedded preload (or pre-AOT JS bundle) to stdout
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="patch-cc",
        description="Interactive patcher for the Claude Code native binary.",
        epilog=_MAIN_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.set_defaults(func=cmd_menu)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser(
        "apply",
        help="bake the saved selection into the installed binary",
        description="Bake the selection the menu would open on -- the saved one, "
        "else what the installed binary records, else the default set -- into "
        "the installed Claude binary. Always starts from a pristine copy, so "
        "re-applying replaces the previous set rather than stacking on it.",
    ).set_defaults(func=cmd_apply)
    sub.add_parser(
        "restore", help="restore the original binary from backup"
    ).set_defaults(func=cmd_restore)
    sub.add_parser(
        "hook",
        help="print a shell function that applies after `claude update`",
        description="Print a POSIX shell function for your shell's startup file "
        "(zsh, bash, dash, ksh): `claude update` runs as itself, then `apply` "
        "when it installed a new build, run from where this patch-cc came from: "
        "the newest release on PyPI, the newest commit of a git repository, or "
        "a local checkout as it stands.",
    ).set_defaults(func=cmd_hook)

    p_doctor = sub.add_parser(
        "doctor", help="check every patch against a build, bake and boot it"
    )
    p_doctor.add_argument(
        "path", nargs="?", help="binary to check (default: the installed one)"
    )
    p_doctor.set_defaults(func=cmd_doctor)
    p_extract = sub.add_parser(
        "extract", help="dump the embedded preload (or pre-AOT JS) from a binary"
    )
    p_extract.add_argument("path", help="path to a Claude native binary")
    p_extract.set_defaults(func=cmd_extract)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, BunError, ValueError) as exc:
        err(str(exc))
        return 1
    except KeyboardInterrupt:
        console.print("\n[dim]cancelled[/dim]")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
