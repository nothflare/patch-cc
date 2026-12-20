"""Mach-O Bun blob handling for macOS, via LIEF.

The blob is one ``__BUN,__bun`` section, or from 2.1.347 one blob split over
three sections laid back to back in the file and in memory (:data:`SPLIT`):
``__BUN,__bun_data`` (the size prefix and the AOT image's header and data),
``__BUN_CODE,__bun_code`` (the AOT image's machine code, mapped executable) and
``__BUN_DATA,__bun_data`` (the rest of the arena, the module table and the
trailer). Read as one range, it is the same blob the single section held.

Unlike ELF, we use LIEF to write here. Mach-O segment growth means shifting
``__LINKEDIT`` and fixing every load command that references it -- LIEF does
that correctly, and it has no pathological relocation behaviour on Mach-O
(growth is page-aligned and bounded, so there is no size blow-up).

Any edit invalidates the code signature, and on Apple Silicon an unsigned or
stale-signature binary is killed on launch rather than merely warned about. So
the signature is removed before writing and an ad-hoc one is applied after.
"""

from __future__ import annotations

import shutil
import subprocess
from itertools import pairwise
from pathlib import Path

from .errors import BunError

SEGMENT = "__BUN"
SECTION = "__bun"
#: A split blob's sections, in file order.
SPLIT = (
    ("__BUN", "__bun_data"),
    ("__BUN_CODE", "__bun_code"),
    ("__BUN_DATA", "__bun_data"),
)


class MachOError(BunError):
    """The Mach-O could not be read or rewritten."""


def app_bundle(binary: Path) -> Path | None:
    """The ``.app`` whose main executable ``binary`` is, or ``None``.

    From 2.1.353 at least, Claude installs on macOS as ``versions/<v>`` linking to
    ``bundles/<v>@<id>/claude.app/Contents/MacOS/claude``.
    """
    if binary.parent.name != "MacOS" or binary.parent.parent.name != "Contents":
        return None
    app = binary.parent.parent.parent
    return app if app.suffix == ".app" else None


def _lief():
    try:
        import lief
    except ImportError as exc:  # pragma: no cover - platform dependent
        raise MachOError(
            "LIEF is required to patch macOS binaries. Install it with "
            "`uv tool install patch-cc` or `pip install lief`."
        ) from exc
    lief.logging.disable()
    return lief


def _binary(path: str):
    lief = _lief()
    fat = lief.MachO.parse(path)
    if fat is None:
        raise MachOError(f"not a Mach-O binary: {path}")
    # `parse` returns a FatBinary; Claude ships thin per-arch binaries.
    binary = fat.at(0) if hasattr(fat, "at") else fat
    if binary is None:
        raise MachOError(f"no Mach-O slice found in {path}")
    return lief, binary


def _blob_sections(binary) -> list[tuple]:
    """``(segment, section)`` holding the blob: ``__BUN,__bun``, or the three
    of :data:`SPLIT`.

    A split blob is read as one range, so its sections must follow each other
    with no gap, in the file and in memory. Each segment is looked up by name
    and carried beside its section: LIEF's ``Section.segment`` leaves objects
    alive that nanobind reports as leaked at exit.
    """
    segment = binary.get_segment(SEGMENT)
    if segment is None:
        raise MachOError(f"no {SEGMENT} segment -- not a Bun standalone binary")
    single = segment.get_section(SECTION)
    if single is not None:
        return [(segment, single)]
    sections = []
    for segment_name, section_name in SPLIT:
        part = binary.get_segment(segment_name)
        section = part.get_section(section_name) if part is not None else None
        if section is None:
            raise MachOError(
                f"no {SEGMENT},{SECTION} section, and no {segment_name},"
                f"{section_name} of a split blob"
            )
        sections.append((part, section))
    for (_, before), (_, after) in pairwise(sections):
        if (
            before.offset + before.size != after.offset
            or before.virtual_address + before.size != after.virtual_address
        ):
            raise MachOError(
                "the split Bun blob's sections are not back to back -- the "
                "layout may have changed, refusing to read it as one blob"
            )
    return sections


def read_section(path: str) -> bytes:
    _lief_mod, binary = _binary(path)
    sections = [section for _, section in _blob_sections(binary)]
    if len(sections) == 1:
        return bytes(sections[0].content)
    with open(path, "rb") as handle:
        handle.seek(sections[0].offset)
        return handle.read(sum(int(section.size) for section in sections))


def _page_size(lief, binary) -> int:
    try:
        return (
            16384
            if binary.header.cpu_type == lief.MachO.Header.CPU_TYPE.ARM64
            else 4096
        )
    except AttributeError:  # pragma: no cover - LIEF API drift
        return 16384


def write_section(path: str, payload: bytes, out_path: str | None = None) -> None:
    """Replace the blob with ``payload`` and re-sign ad-hoc."""
    out_path = out_path or path
    lief, binary = _binary(path)

    if binary.has_code_signature:
        binary.remove_signature()

    sections = _blob_sections(binary)
    # The rewrite only ever grows the blob (docs/INTERNALS.md): the edited
    # modules' text is appended and nothing pristine moves. Growth is what
    # LIEF's Mach-O support does well -- page-aligned and bounded -- so the
    # two containers behave the same way.
    if len(sections) == 1:
        _grow_and_fill(lief, binary, *sections[0], payload)
        binary.write(out_path)
        codesign(out_path)
        return

    # Of a split blob only the first section (size prefix, AOT header) and the
    # last (table and tail, where the module is appended) change; the last is
    # the one that grows, so the first keeps its file offset.
    (_, first), (_, code), last = sections
    head, middle = int(first.size), int(code.size)
    with open(path, "rb") as handle:
        handle.seek(code.offset)
        unchanged = handle.read(middle) == payload[head : head + middle]
    if not unchanged:
        raise MachOError(
            "the rewrite would change __BUN_CODE,__bun_code -- refusing, only "
            "the first and last sections of a split blob may change"
        )
    _grow_and_fill(lief, binary, *last, payload[head + middle :])
    binary.write(out_path)
    with open(out_path, "r+b") as handle:
        handle.seek(first.offset)
        handle.write(payload[:head])
    codesign(out_path)


def _grow_and_fill(lief, binary, segment, section, content: bytes) -> None:
    grow = len(content) - int(section.size)
    if grow > 0:
        page = _page_size(lief, binary)
        aligned = -(-grow // page) * page
        if not binary.extend_segment(segment, aligned):
            raise MachOError(f"failed to extend {segment.name} by {aligned} bytes")
    section.content = list(content)
    section.size = len(content)


def codesign(path: str) -> None:
    """Apply an ad-hoc signature. Required for the binary to run on arm64."""
    if not shutil.which("codesign"):  # pragma: no cover - macOS only
        raise MachOError("`codesign` not found; cannot sign the patched binary")
    result = subprocess.run(
        ["codesign", "--sign", "-", "--force", path],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:  # pragma: no cover - macOS only
        raise MachOError(f"codesign failed: {result.stderr.strip()}")
