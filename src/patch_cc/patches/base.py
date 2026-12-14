"""Patch framework: options, outcomes, settings, and the runtime config they populate."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..bun import Bundle
    from ..custom_models import CustomModel

GROUP_OUTPUT = "Output & display"
GROUP_MODELS = "Models & effort"
GROUP_CHROME = "Chrome & branding"

#: Default brand: the name shown unless the user overrides it.
DEFAULT_BRAND = "Claude Code"

#: Default --version marker text.
DEFAULT_SUFFIX = "(patched)"

#: Whether `thinking-inline` folds a thinking block once newer output has
#: pushed it off screen, and what the folded line shows: Claude's own
#: "Thought for 12s" line, or the first line of the thinking. Or it leaves the
#: block open (the default, so a replay bakes what it baked before).
FOLD_NEVER = "never"
FOLD_TIME = "thought-time"
FOLD_FIRST_LINE = "first-line"

#: Each fold, with the words the menu and the report show it by.
FOLDS = {
    FOLD_NEVER: "Stays open",
    FOLD_TIME: "Auto fold · thought for Ns",
    FOLD_FIRST_LINE: "Auto fold · first line",
}


def derived_brand() -> str:
    """The branding default: the system username, possessive."""
    import getpass

    try:
        user = getpass.getuser().strip()
    except Exception:  # noqa: BLE001 - however it fails, the answer is the same
        user = ""
    return f"{user}'s Code" if user else DEFAULT_BRAND


@dataclass(slots=True)
class Options:
    """User customisation handed to every patch."""

    brand: str = DEFAULT_BRAND
    version_suffix: str = DEFAULT_SUFFIX
    subagent_models: dict[str, str] = field(default_factory=dict)
    custom_models: list[CustomModel] = field(default_factory=list)
    endpoint: str = ""
    #: Whether an inline thinking block folds once off screen (:data:`FOLDS`).
    inline_fold: str = FOLD_NEVER

    @property
    def rebrands(self) -> bool:
        return self.brand != DEFAULT_BRAND


@dataclass(slots=True)
class RuntimeConfig:
    """The combined runtime hooks requested by the selected patches.

    Every patch populates its own slice of this object; :mod:`patch_cc.patches.preload`
    then renders one cohesive ``/$bunfs/root/__patch_cc.js`` module (and, when
    needed, one official plugin hooks module) with no stacked wrappers and no
    dead code for unselected patches.
    """

    tool_calls: bool = False
    create_diff: bool = False
    tool_icon: bool = False
    strip_atis: bool = False
    thinking_inline: bool = False
    thinking_fold: str = FOLD_NEVER
    live_thinking: bool = False
    subagent_prompt: bool = False
    max_effort: bool = False
    subagent_models: dict[str, str] = field(default_factory=dict)
    spinner_tips: bool = False
    peer_envelope: bool = False
    brand: str | None = None
    version_suffix: str | None = None
    endpoint: str = ""
    custom_models: list[CustomModel] = field(default_factory=list)


@dataclass(slots=True)
class Outcome:
    """What a patch configured and whether it succeeded."""

    candidates: int = 0
    applied: int = 0
    notes: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def landed(self) -> bool:
        return self.candidates > 0 and self.applied > 0

    @property
    def health(self) -> str:
        """``ok`` / ``broken`` -- the single verdict every surface renders."""
        if not self.landed or self.error:
            return "broken"
        return "ok"

    def failures(self) -> list[str]:
        return [self.error] if self.error else []

    def note(self, message: str) -> None:
        self.notes.append(message)


PatchFn = Callable[["Bundle", Options, RuntimeConfig, Outcome], None]


@dataclass(frozen=True, slots=True)
class Setting:
    """Where a configurable patch's chosen value lives in the manifest and cache."""

    key: str
    recorded: Callable[[Options], bool]
    to_manifest: Callable[[Options], object]
    from_manifest: Callable[[Options, object], None]
    to_cache: Callable[[Options], object]
    from_cache: Callable[[Options, object], None]


def string_setting(
    key: str, field: str, default: str, *, choices: tuple[str, ...] = ()
) -> Setting:
    """A :class:`Setting` for a plain string value (``brand``, ``suffix``).

    ``choices`` names the only values there are (``inline_fold``): anything
    else read back, a hand-edited file's or an older tool's, is the default.
    """

    def parse(value: object) -> str:
        known = isinstance(value, str) and value and (not choices or value in choices)
        return value if known and isinstance(value, str) else default

    def write(options: Options) -> str:
        return getattr(options, field)

    def read(options: Options, value: object) -> None:
        setattr(options, field, parse(value))

    return Setting(
        key=key,
        recorded=lambda o: getattr(o, field) != default,
        to_manifest=write,
        from_manifest=read,
        to_cache=write,
        from_cache=read,
    )


@dataclass(slots=True)
class Patch:
    id: str
    title: str
    group: str
    fn: PatchFn
    default: bool = True
    hidden: bool = False
    setting: Setting | None = None

    def run(self, bundle: Bundle, options: Options, config: RuntimeConfig) -> Outcome:
        """Configure this patch into ``config``, surviving its own failure."""
        outcome = Outcome()
        try:
            self.fn(bundle, options, config, outcome)
        except Exception as exc:  # noqa: BLE001 - one bad patch must not abort the run
            outcome.error = f"raised {type(exc).__name__}: {exc}"
        return outcome


def js_string(value: str) -> str:
    """``value`` as a complete, quoted JS string literal."""
    return json.dumps(value)
