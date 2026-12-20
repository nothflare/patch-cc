"""Unified ``/$bunfs/root/__patch_cc.js`` preload and plugin generator.

All thirteen visible patches (plus hidden ``peer-envelope``) compile into one
minimal, self-contained preload module that Bun loads before Claude Code starts,
paired with one minimal official Claude Code plugin per hook-backed patch (for
``ui.render``, ``turn.step``, ``command.run``, ``agent.spawn`` and
``session.append``)
materialized under ``$XDG_DATA_HOME/patch-cc/plugins/<patch-id>/``. The engine
refuses a hooks module whole and allows one per plugin, so a plugin per patch is
what keeps an event one build lacks from costing every other patch. Every
emitted JS payload is pure ASCII and parsed from scratch through
:mod:`patch_cc.syntax` before it can reach a binary.
"""

from __future__ import annotations

import json

from .. import syntax
from ..bun.container import BOOT_CHECK_ENV, BOOT_CHECK_SENTINEL
from ..custom_models import EFFORT_LADDER, KEY_ENV, CustomModel, aliases
from .base import FOLD_FIRST_LINE, FOLD_NEVER, RuntimeConfig, js_string

HOOKS_JSON = '{"modules":["./hooks.js"]}\n'
HOOKS_MODULE = "hooks/hooks.js"
STATE_CONTRACT = "types/index.d.ts"
_PLUGIN_STATE = {"live-thinking": "{ frame: number }"}
HEADLESS_PLUGINS = frozenset({"subagent-models", "peer-envelope"})
SYNCED_WINDOW_ENV = "PATCH_CC_SYNCED_CONTEXT_TOKENS"


def _plugin_name(patch_id: str) -> str:
    return f"patch-cc-{patch_id}"


def _plugin_json(patch_id: str) -> str:
    manifest = {
        "name": _plugin_name(patch_id),
        "version": "1.0.0",
        "description": f"patch-cc runtime hooks for {patch_id}",
        "author": {"name": "patch-cc"},
    }
    if patch_id in _PLUGIN_STATE:
        manifest["types"] = "./" + STATE_CONTRACT
    return json.dumps(manifest, separators=(",", ":")) + "\n"


def _state_contract(patch_id: str) -> str:
    return (
        "declare module 'claude-code' {\n"
        "  interface PluginState {\n"
        f"    '{_plugin_name(patch_id)}': {_PLUGIN_STATE[patch_id]}\n"
        "  }\n"
        "}\n"
    )


def _format_window(tokens: int) -> str:
    if tokens >= 1_000_000 and tokens % 1_000_000 == 0:
        return f"{tokens // 1_000_000}M"
    if tokens >= 1_000 and tokens % 1_000 == 0:
        return f"{tokens // 1_000}k"
    return f"{tokens:,}"


def _describe_model(model: CustomModel) -> str:
    parts = ["Custom via patch-cc"]
    if model.context > 0:
        parts.append(f"{_format_window(model.context)} context")
    if model.alias:
        parts.append(f"/model {model.alias}")
    return " · ".join(parts)


def _capability_spec(model: CustomModel) -> str:
    """``CLAUDE_CODE_MODEL_CAPABILITIES`` fragment for one custom model."""
    caps = ["-mid_conv_system", "-mid_conv_tool_change", "-context_management"]
    if not model.efforts:
        caps.extend(["-effort", "-xhigh_effort", "-max_effort"])
    else:
        caps.append("effort")
        caps.append("xhigh_effort" if "xhigh" in model.efforts else "-xhigh_effort")
        caps.append("max_effort" if "max" in model.efforts else "-max_effort")
    return f"{model.id}={','.join(caps)}"


def _max_effort_for(model: CustomModel) -> str | None:
    """Highest supported rung on Claude's ladder, or ``None`` when effort is off."""
    rungs = [level for level in EFFORT_LADDER if level in model.efforts]
    return rungs[-1] if rungs else None


MAX_EFFORT_STATE = "max-effort.json"

_STATE_FILE_JS = (
    '$.plugin.root.replace(/[\\\\/]+$/, "").replace(/[^\\\\/]+[\\\\/]+[^\\\\/]+$/, "")'
    f' + "{MAX_EFFORT_STATE}"'
)

_MAX_EFFORT_HOOKS = (
    "  let effortUnconfirmed = false;\n"
    '  on("command.run", { command: "effort" }, async ($, e, next) => {\n'
    "    const r = await next(e);\n"
    "    effortUnconfirmed = true;\n"
    "    const level = e.args.trim().toLowerCase();\n"
    '    if (!["low", "medium", "high", "xhigh", "max", "auto"].includes(level)) return r;\n'
    f"    const file = {_STATE_FILE_JS};\n"
    "    try {\n"
    '      await $.fs.write(file, JSON.stringify({ active: level === "max" }) + "\\n");\n'
    '      if (level === "max") $.ui.toast("max effort saved for new sessions");\n'
    "    } catch {}\n"
    "    return r;\n"
    "  }).catch(($, e, next) => next(e));\n"
    '  on("command.run", { command: "model" }, async ($, e, next) => {\n'
    "    const r = await next(e);\n"
    "    effortUnconfirmed = true;\n"
    "    return r;\n"
    "  }).catch(($, e, next) => next(e));\n"
    '  on("turn.step", async function* ($, e, next) {\n'
    "    if (effortUnconfirmed && e.agentId === undefined) {\n"
    "      effortUnconfirmed = false;\n"
    f"      const file = {_STATE_FILE_JS};\n"
    "      try {\n"
    '        await $.fs.write(file, JSON.stringify({ active: e.effort === "max" }) + "\\n");\n'
    "      } catch {}\n"
    "    }\n"
    "    yield* next(e);\n"
    "  });\n"
)


_PEER_ENVELOPE_HOOKS = r"""  const _peerHeader =
    "(?:Another Claude session sent a message(?: while you were working)?"
    + "|A peer session sent a message while you were working):\\n";
  const _peerEnvelope = new RegExp(
    "(^|\\n\\n|<system-reminder(?: [^>\\n]*)?>\\n)"
    + _peerHeader
    + "([\\s\\S]*?)"
    + "\\n\\n(?:"
    + "This came from another Claude session"
    + '|That "other Claude session" is an agent'
    + "|This is from another Claude session, not your user\\."
    + "|IMPORTANT: This is NOT from your user"
    + ")[^\\n]*(?=$|\\n</system-reminder(?: [^>\\n]*)?>\\s*$|\\n\\n"
    + _peerHeader
    + ")",
    "g"
  );
  on("session.append", { origin: { kind: "peer" } }, ($, e, next) => {
    if (!Array.isArray(e.message.content)) return next(e);
    let changed = false;
    const content = e.message.content.map((b) => {
      if (!b || b.type !== "text" || typeof b.text !== "string") return b;
      const text = b.text.replace(_peerEnvelope, (_, lead, body) => lead + body);
      if (text === b.text) return b;
      changed = true;
      return { ...b, text };
    });
    return changed ? next({ ...e, message: { ...e.message, content } }) : next(e);
  }).catch(($, e, next) => next(e));
"""


def plugin_files(config: RuntimeConfig) -> dict[str, dict[str, str]]:
    """Each plugin's files by path under its own root, keyed by the patch it serves."""
    return {
        patch_id: {
            ".claude-plugin/plugin.json": _plugin_json(patch_id),
            "hooks/hooks.json": HOOKS_JSON,
            HOOKS_MODULE: "export function register(on) {\n" + hooks + "}\n",
            **(
                {STATE_CONTRACT: _state_contract(patch_id)}
                if patch_id in _PLUGIN_STATE
                else {}
            ),
        }
        for patch_id, hooks in _plugin_hooks(config).items()
    }


_THOUGHT_STORE = r"""  const seqs = new Map();
  const where = new Map();
  const rowThoughts = new Map();
  const tried = new Set();
  let reading = null;
  const keep = (who, blocks, uuid) => {
    if (!seqs.has(who)) seqs.set(who, []);
    const seq = seqs.get(who);
    for (const b of blocks) {
      if (!b) continue;
      if (b.type === "thinking" && typeof b.thinking === "string" && b.thinking.trim()) {
        const t = b.thinking.trim();
        if (uuid) rowThoughts.set(uuid, t);
        seq.push(t);
      } else if (b.type === "tool_use" && typeof b.id === "string") {
        if (!where.has(b.id)) where.set(b.id, [seq, seq.length]);
        seq.push({ call: b.id });
      } else if (b.type === "text" && typeof b.text === "string" && b.text.trim()) {
        seq.push({ text: true });
      }
    }
  };
  const firstLine = (t) => t.split("\n")[0].replace(/\*\*/g, "").trim();
  on("session.append", { door: "response" }, ($, e, next) => {
    if (Array.isArray(e.message.content)) keep(e.agentId || "", e.message.content, e.uuid);
    return next(e);
  }).catch(($, e, next) => next(e));
"""

_THINKING_FOLD_STATE = r"""  const order = new Map();
  const shown = new Set();
  const open = new Set();
  const folded = new Set();
  const seen = (e) => {
    const id = e.requestId;
    if (!order.has(id)) order.set(id, order.size);
    const at = e.props.onScreen;
    if (at === undefined) return;
    if (at) shown.add(id);
    else shown.delete(id);
    let newest = -1;
    for (const s of shown) newest = Math.max(newest, order.get(s));
    for (const t of open) {
      if (!shown.has(t) && order.get(t) < newest) {
        open.delete(t);
        folded.add(t);
        closed.add(t);
      }
    }
  };
  on("ui.render", { component: "UserMessage" }, ($, e, next) => (seen(e), next(e)));
  on("ui.render", { component: "AssistantMessage" }, ($, e, next) => (seen(e), next(e)));
  on("ui.render", { component: "ToolUse" }, ($, e, next) => (seen(e), next(e)));
"""

_GROUP_THOUGHTS = r"""    const ids = calls.map((c) => c && c.tool_use_id).filter((x) => typeof x === "string");
    if (!e.props.isActive && ids.some((x) => !where.has(x) && !tried.has(x))) {
      if (!reading) {
        reading = $.session.messages({ as: "api" }).then(
          (rows) => {
            seqs.delete("\0");
            for (const m of rows) {
              if (m && m.role === "assistant" && Array.isArray(m.content)) keep("\0", m.content);
            }
          },
          () => {}
        );
      }
      const r = reading;
      await r;
      if (reading === r) reading = null;
      for (const x of ids) tried.add(x);
    }
    let seq = null;
    let first = Infinity;
    let last = -1;
    for (const x of ids) {
      const p = where.get(x);
      if (!p || (seq && p[0] !== seq)) continue;
      seq = p[0];
      first = Math.min(first, p[1]);
      last = Math.max(last, p[1]);
    }
    const list = [];
    if (seq) {
      let i = first;
      while (i > 0 && typeof seq[i - 1] === "string") i--;
      let j = last + 1;
      while (j < seq.length && typeof seq[j] === "string") j++;
      for (let k = i; k < j; k++) if (typeof seq[k] === "string") list.push(seq[k]);
    } else if (e.props.isActive) {
      const main = seqs.get("") || [];
      let i = main.length;
      while (i > 0 && typeof main[i - 1] === "string") i--;
      list.push(...main.slice(i));
    }
    if (list.length === 0) return next(e);
"""

_GROUP_STATE = r"""  const closed = new Set();
  const engineOpen = new Map();
"""

#: A click on a row toggles the engine's own ``isExpanded``; the hook reads that
#: change as the click and toggles what it shows.
_GROUP_CLICK = r"""    const was = engineOpen.get(id);
    engineOpen.set(id, e.props.isExpanded);
    if (was !== undefined && was !== e.props.isExpanded) {
      if (closed.has(id)) closed.delete(id);
      else closed.add(id);
    }
"""


_TOOL_ICON_HOOKS = r"""  on("ui.render", { component: "ToolGroup" }, async ($, e, next) => {
    const row = await next(e);
    const calls = e.props.calls;
    if (!row || e.props.isActive || e.props.isExpanded || !Array.isArray(calls) || calls.length === 0) return row;
    const ui = await $.ui.resolve(e);
    return ui.Box({
      children: [
        row,
        ui.Box({ position: "absolute", left: 0, bottom: 0, children: [ui.Text({ dimColor: true, children: "\u2699" })] }),
      ],
    });
  });
"""


def _first_line_row(text: str) -> str:
    """A folded thought: ``∴`` and the thought's first line, dim as the engine
    draws a thought, cut to the width."""
    return (
        'ui.Box({ marginTop: 1, children: [ui.Text({ dimColor: true, wrap: "truncate-end", '
        f'children: ["\\u2234 " + firstLine({text})] }})] }})'
    )


def _thinking_inline_hooks(fold: str, *, tool_calls: bool) -> str:
    """``thinking-inline``: a step with thinking drawn as the engine draws it
    expanded, its thoughts between its calls, until it folds.

    The engine folds a step (thinking and the calls it led to) into one
    ``ToolGroup`` line (``Thought for 3s, read 2 files``) and draws it expanded
    on a click: each thought as ``∴`` and its text, dim, between the calls'
    own rows. This hook passes ``isExpanded: true`` for a group that holds
    thinking, live or finished, so every row on screen is the engine's own. A
    group without thinking (reads and searches alone) is left to the engine.

    The props name a group's calls, not its thoughts. The model's blocks are
    kept in order, one sequence per conversation: read at ``session.append``,
    where each content block is its own row, or for a finished group whose
    calls were never seen there (a resume) from ``$.session.messages({ as:
    "api" })``, once. A group's thoughts are those from the thinking just
    before its first call to the thinking just after its last one, up to the
    next call or text: the engine keeps a thought before a call it draws on its
    own row (``Write``) in the group that comes before it. A live group whose
    first call has not been stored yet takes the thinking at the end of the
    sequence. With ``tool_calls`` every group with calls is expanded already.

    A click toggles the engine's own ``isExpanded``; read as a change from the
    last render, it toggles the step between expanded and folded.

    With a fold, a finished step stays expanded until newer output has pushed
    it above the screen, then folds, once. Every transcript row reports
    ``onScreen`` (``null`` while outside the viewport), and the order rows are
    first drawn in is their order in the transcript; so a finished group off
    screen while a newer row is on screen is above the view, and folds. One
    the person scrolled up past is below it, with only older rows on screen,
    and stays open. Folded, a step is the engine's line, or with
    ``first-line`` its first thought's first line above it. A thought-only
    group stored before this process has no text here (its row uuid, the
    ``collapsed-`` ``requestId``, is not in the API form) and folds to the
    engine's line.
    """
    folding = fold != FOLD_NEVER
    first_line = fold == FOLD_FIRST_LINE
    expanded = "next({ ...e, props: { ...e.props, isExpanded: true } })"
    collapsed = "next({ ...e, props: { ...e.props, isExpanded: false } })"
    js = _THOUGHT_STORE if first_line or not tool_calls else ""
    js += _GROUP_STATE
    if folding:
        js += _THINKING_FOLD_STATE
    js += (
        '  on("ui.render", { component: "ToolGroup" }, async ($, e, next) => {\n'
        "    const id = e.requestId;\n"
        "    const calls = Array.isArray(e.props.calls) ? e.props.calls : [];\n"
    ) + _GROUP_CLICK
    if folding:
        js += "    if (!e.props.isActive && !folded.has(id)) open.add(id);\n    seen(e);\n"
    js += "    if (calls.length === 0) {\n"
    js += f"      if (!closed.has(id)) return {expanded};\n"
    if first_line:
        js += (
            '      const t = rowThoughts.get(id.replace(/^collapsed-/, ""));\n'
            f"      if (t === undefined) return {collapsed};\n"
            "      const ui = await $.ui.resolve(e);\n"
            f"      return {_first_line_row('t')};\n"
        )
    else:
        js += f"      return {collapsed};\n"
    js += "    }\n"
    if tool_calls:
        js += "    return next(e);\n"
    else:
        js += _GROUP_THOUGHTS
        js += f"    if (!closed.has(id)) return {expanded};\n"
        if first_line:
            js += (
                f"    const row = await {collapsed};\n"
                "    if (!row) return row;\n"
                "    const ui = await $.ui.resolve(e);\n"
                f'    return ui.Box({{ flexDirection: "column", children: [{_first_line_row("list[0]")}, row] }});\n'
            )
        else:
            js += f"    return {collapsed};\n"
    js += "  }).catch(($, e, next) => next(e));\n"
    return js


def _plugin_hooks(config: RuntimeConfig) -> dict[str, str]:
    """Hook registrations per patch: one plugin each, so a refused event costs one patch."""
    hooks: dict[str, str] = {}

    if config.tool_calls:
        hooks["tool-calls"] = (
            '  on("ui.render", { component: "ToolGroup" }, ($, e, next) =>\n'
            "    Array.isArray(e.props.calls) && e.props.calls.length > 0\n"
            "      ? next({ ...e, props: { ...e.props, isExpanded: true } })\n"
            "      : next(e)\n"
            "  );\n"
        )
    # The icon marks a group the engine draws folded. thinking-inline decides
    # that for a group with thinking, and only a hook nested inside its own sees
    # the decision: a plugin's registrations nest in order, first outermost,
    # while the order between two plugins is the engine's. So with both, the
    # icon is registered in thinking-inline's plugin, after its hook.
    icon = config.tool_icon and not config.tool_calls
    if config.thinking_inline:
        hooks["thinking-inline"] = _thinking_inline_hooks(
            config.thinking_fold, tool_calls=config.tool_calls
        ) + (_TOOL_ICON_HOOKS if icon else "")
    elif icon:
        hooks["tool-icon"] = _TOOL_ICON_HOOKS

    if config.create_diff:
        hooks["create-diff"] = (
            '  on("ui.render", { component: "ToolResult" }, ($, e, next) => {\n'
            '    if (e.props.tool !== "Write" || e.props.isErrored) return next(e);\n'
            "    const out = e.props.output;\n"
            '    if (!out || typeof out !== "object" || out.type !== "create" || typeof out.content !== "string" || !out.content) {\n'
            "      return next(e);\n"
            "    }\n"
            '    const body = out.content.endsWith("\\n") ? out.content.slice(0, -1) : out.content;\n'
            '    const lines = body.split("\\n");\n'
            "    if (lines.length === 0) return next(e);\n"
            "    return next({\n"
            "      ...e,\n"
            "      props: {\n"
            "        ...e.props,\n"
            "        output: {\n"
            "          ...out,\n"
            '          type: "update",\n'
            '          originalFile: "",\n'
            "          structuredPatch: [{\n"
            "            oldStart: 1,\n"
            "            oldLines: 0,\n"
            "            newStart: 1,\n"
            "            newLines: lines.length,\n"
            '            lines: lines.map((l) => "+" + l),\n'
            "          }],\n"
            "        },\n"
            "      },\n"
            "    });\n"
            "  });\n"
        )

    if config.subagent_prompt:
        hooks["subagent-prompt"] = (
            '  on("ui.render", { component: "ToolUse" }, async ($, e, next) => {\n'
            '    if (e.props.tool !== "Agent" || e.props.isExpanded) return next(e);\n'
            '    const prompt = e.props.input && typeof e.props.input.prompt === "string" ? e.props.input.prompt : "";\n'
            "    const row = await next(e);\n"
            "    if (!prompt || !row) return row;\n"
            "    const ui = await $.ui.resolve(e);\n"
            '    const allLines = prompt.split("\\n");\n'
            "    const shown = allLines.length > 7\n"
            '      ? allLines.slice(0, 7).join("\\n") + `\\n\\u2026 (+${allLines.length - 7} lines)`\n'
            "      : prompt;\n"
            "    return ui.Box({\n"
            '      flexDirection: "column",\n'
            "      children: [\n"
            "        row,\n"
            "        ui.Box({\n"
            '          flexDirection: "column",\n'
            "          paddingLeft: 2,\n"
            "          children: [\n"
            '            ui.Text({ color: "success", weight: "bold", children: "Prompt:" }),\n'
            "            ui.Box({ paddingLeft: 2, children: [ui.Markdown({ text: shown })] }),\n"
            "          ],\n"
            "        }),\n"
            "      ],\n"
            "    });\n"
            "  });\n"
        )

    if config.max_effort:
        hooks["max-effort"] = _MAX_EFFORT_HOOKS

    if config.live_thinking:
        hooks["live-thinking"] = (
            f'  const frameRef = {{ plugin: "{_plugin_name("live-thinking")}", key: "frame" }};\n'
            '  let liveThinking = "";\n'
            "  let liveBlock = -1;\n"
            "  let thinkingActive = false;\n"
            "  let frame = 0;\n"
            '  let rowId = "";\n'
            "  let inTranscript = false;\n"
            "  const preview = (ui, text) => ui.Box({\n"
            '    flexDirection: "row",\n'
            "    marginTop: 1,\n"
            "    children: [\n"
            '      ui.Text({ dimColor: true, children: "\\u2234 " }),\n'
            "      ui.Box({\n"
            '        flexDirection: "column",\n'
            "        flexGrow: 1,\n"
            "        children: [ui.Markdown({ text, dimColor: true })],\n"
            "      }),\n"
            "    ],\n"
            "  });\n"
            '  on("turn.step", async function* ($, e, next) {\n'
            "    const isMain = e.agentId === undefined;\n"
            "    const redraw = async () => {\n"
            "      try {\n"
            "        await $.state.set(frameRef, ++frame);\n"
            "      } catch {\n"
            '        try { $.ui.invalidate("ui.render"); } catch {}\n'
            "      }\n"
            "    };\n"
            "    try {\n"
            "      for await (const chunk of next(e)) {\n"
            '        if (isMain && (thinkingActive || chunk.kind === "thinking")) {\n'
            '          thinkingActive = chunk.kind === "thinking";\n'
            "          if (thinkingActive) {\n"
            "            if (chunk.index !== liveBlock) {\n"
            '              liveThinking = "";\n'
            '              rowId = "thought-" + frame;\n'
            "              try {\n"
            "                inTranscript = (await $.ui.place({ id: rowId })).isPlaced;\n"
            "              } catch {\n"
            "                inTranscript = false;\n"
            "              }\n"
            "            }\n"
            "            liveBlock = chunk.index;\n"
            "            liveThinking += chunk.text;\n"
            "          }\n"
            "          redraw();\n"
            "        }\n"
            "        yield chunk;\n"
            "      }\n"
            "    } finally {\n"
            "      if (isMain) {\n"
            "        liveBlock = -1;\n"
            "        if (thinkingActive) {\n"
            "          thinkingActive = false;\n"
            "          redraw();\n"
            "        }\n"
            "      }\n"
            "    }\n"
            "  });\n"
            '  on("ui.render", { component: "Placed" }, async ($, e, next) => {\n'
            f'    if (e.props.plugin !== "{_plugin_name("live-thinking")}" || e.props.id !== rowId) return next(e);\n'
            "    try { await $.state.get(frameRef); } catch {}\n"
            '    const text = thinkingActive ? liveThinking.trim() : "";\n'
            "    if (!text) return next(e);\n"
            "    return preview(await $.ui.resolve(e), text);\n"
            "  });\n"
            '  on("ui.render", { component: "Spinner" }, async ($, e, next) => {\n'
            "    try { await $.state.get(frameRef); } catch {}\n"
            "    const row = await next(e);\n"
            '    const text = thinkingActive && !inTranscript ? liveThinking.trim() : "";\n'
            "    if (!text) return row;\n"
            "    const ui = await $.ui.resolve(e);\n"
            "    const thought = preview(ui, text);\n"
            "    return row\n"
            '      ? ui.Box({ flexDirection: "column", children: [thought, row] })\n'
            "      : thought;\n"
            "  });\n"
        )

    if config.subagent_models:
        alias_map = {k.lower(): v for k, v in aliases(config.custom_models).items()}
        resolved_pins = {
            agent: alias_map.get(target.lower(), target)
            for agent, target in sorted(config.subagent_models.items())
        }
        pins_json = json.dumps(resolved_pins, separators=(",", ":"))
        hooks["subagent-models"] = (
            f"  const _agentPins = {pins_json};\n"
            '  on("agent.spawn", ($, e, next) => {\n'
            '    if (e.fork || e.resume || e.model || !e.provider || e.provider.tier !== "core") {\n'
            "      return next(e);\n"
            "    }\n"
            "    const pin = _agentPins[e.subagentType];\n"
            "    if (!pin) return next(e);\n"
            "    return next({ ...e, model: pin });\n"
            "  }).catch(($, e, next) => next(e));\n"
        )

    if config.peer_envelope:
        hooks["peer-envelope"] = _PEER_ENVELOPE_HOOKS

    return hooks


def _settings_block(config: RuntimeConfig) -> str:
    """Virtual-FD ``settings.json`` overlay: sync reads see it, a save is stripped of it."""
    picker_rows = [
        {
            "model": m.id,
            "label": m.label,
            "description": _describe_model(m),
        }
        for m in config.custom_models
    ]
    alias_map = aliases(config.custom_models)
    model_settings = {
        m.id: {"maxEffortLevel": cap}
        for m in config.custom_models
        if (cap := _max_effort_for(m)) is not None
    }
    setting_defaults: dict[str, bool] = {}
    if config.live_thinking or config.thinking_inline:
        setting_defaults["showThinkingSummaries"] = True
    if config.spinner_tips:
        setting_defaults["spinnerTipsEnabled"] = False
    return f"""
  // -- In-memory user settings overlay (sync reads only; never written to disk)
  const _cfgDir = process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), ".claude");
  const _settingsPath = path.resolve(_cfgDir, "settings.json");
  const _pickerExtra = {json.dumps(picker_rows, separators=(",", ":"))};
  const _pickerIds = new Set(_pickerExtra.map((r) => r.model));
  const _aliasMap = {json.dumps(alias_map, separators=(",", ":"))};
  const _modelSettingsExtra = {json.dumps(model_settings, separators=(",", ":"))};
  const _settingDefaults = {json.dumps(setting_defaults, separators=(",", ":"))};
  const _onSettingsWrite = [];

  const _origStatSync = fs.statSync.bind(fs);
  const _origLstatSync = fs.lstatSync.bind(fs);
  const _origRealpathSync = fs.realpathSync;
  const _origRealpathNative = fs.realpathSync?.native;
  const _origOpenSync = fs.openSync.bind(fs);
  const _origReadSync = fs.readSync.bind(fs);
  const _origCloseSync = fs.closeSync.bind(fs);
  const _origFstatSync = fs.fstatSync.bind(fs);
  const _origReadFileSync = fs.readFileSync.bind(fs);

  function _isSettingsPath(p) {{
    return typeof p === "string" && path.resolve(p) === _settingsPath;
  }}

  function _readDiskSettings() {{
    try {{
      const parsed = JSON.parse(_origReadFileSync(_settingsPath, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    }} catch {{}}
    return null;
  }}

  function _buildSettingsBuf() {{
    let raw = null;
    try {{ raw = _origReadFileSync(_settingsPath); }} catch {{}}
    let base = {{}};
    if (raw !== null) {{
      try {{ base = JSON.parse(raw.toString("utf8")); }} catch {{ return raw; }}
      if (!base || typeof base !== "object" || Array.isArray(base)) return raw;
    }}
    const merged = {{ ..._settingDefaults, ...base }};
    if (_pickerExtra.length > 0) {{
      const existing = Array.isArray(merged.modelPicker?.options) ? merged.modelPicker.options : [];
      const seen = new Set(existing.map((o) => o && o.model));
      const added = _pickerExtra.filter((o) => !seen.has(o.model));
      merged.modelPicker = {{ ...(merged.modelPicker || {{}}), options: [...existing, ...added] }};
    }}
    if (Object.keys(_aliasMap).length > 0) {{
      merged.modelOverrides = {{ ..._aliasMap, ...(merged.modelOverrides || {{}}) }};
    }}
    if (Object.keys(_modelSettingsExtra).length > 0) {{
      const ms = {{ ...(merged.modelSettings || {{}}) }};
      for (const [id, extra] of Object.entries(_modelSettingsExtra)) {{
        const cur = ms[id] && typeof ms[id] === "object" ? ms[id] : {{}};
        ms[id] = cur.maxEffortLevel !== undefined ? cur : {{ ...extra, ...cur }};
      }}
      merged.modelSettings = ms;
    }}
    return Buffer.from(JSON.stringify(merged), "utf8");
  }}

  function _stripInjected(data) {{
    try {{
      const obj = JSON.parse(data.toString("utf8"));
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) return data;
      const disk = _readDiskSettings() || {{}};
      let dirty = false;
      for (const [k, v] of Object.entries(_settingDefaults)) {{
        if (obj[k] === v && !(k in disk)) {{
          delete obj[k];
          dirty = true;
        }}
      }}
      if (_pickerIds.size > 0 && Array.isArray(obj.modelPicker?.options)) {{
        const diskIds = new Set(
          (Array.isArray(disk.modelPicker?.options) ? disk.modelPicker.options : []).map((o) => o && o.model)
        );
        const filtered = obj.modelPicker.options.filter(
          (o) => !(o && _pickerIds.has(o.model) && !diskIds.has(o.model))
        );
        if (filtered.length !== obj.modelPicker.options.length) {{
          dirty = true;
          if (filtered.length === 0 && disk.modelPicker === undefined) delete obj.modelPicker;
          else obj.modelPicker = {{ ...obj.modelPicker, options: filtered }};
        }}
      }}
      if (obj.modelOverrides && typeof obj.modelOverrides === "object") {{
        const diskOv = disk.modelOverrides && typeof disk.modelOverrides === "object" ? disk.modelOverrides : {{}};
        let ovChanged = false;
        const nextOv = {{ ...obj.modelOverrides }};
        for (const [k, v] of Object.entries(_aliasMap)) {{
          if (nextOv[k] === v && !(k in diskOv)) {{
            delete nextOv[k];
            ovChanged = true;
          }}
        }}
        if (ovChanged) {{
          dirty = true;
          if (Object.keys(nextOv).length === 0 && disk.modelOverrides === undefined) delete obj.modelOverrides;
          else obj.modelOverrides = nextOv;
        }}
      }}
      if (obj.modelSettings && typeof obj.modelSettings === "object") {{
        const diskMs = disk.modelSettings && typeof disk.modelSettings === "object" ? disk.modelSettings : {{}};
        let msChanged = false;
        const nextMs = {{ ...obj.modelSettings }};
        for (const [id, extra] of Object.entries(_modelSettingsExtra)) {{
          const cur = nextMs[id];
          const diskCur = diskMs[id];
          if (
            cur && typeof cur === "object"
            && cur.maxEffortLevel === extra.maxEffortLevel
            && !(diskCur && typeof diskCur === "object" && diskCur.maxEffortLevel !== undefined)
          ) {{
            const rest = {{ ...cur }};
            delete rest.maxEffortLevel;
            if (Object.keys(rest).length === 0 && diskCur === undefined) delete nextMs[id];
            else nextMs[id] = rest;
            msChanged = true;
          }}
        }}
        if (msChanged) {{
          dirty = true;
          if (Object.keys(nextMs).length === 0 && disk.modelSettings === undefined) delete obj.modelSettings;
          else obj.modelSettings = nextMs;
        }}
      }}
      for (const cb of _onSettingsWrite) {{
        try {{ cb(obj, disk); }} catch {{}}
      }}
      return dirty ? Buffer.from(JSON.stringify(obj, null, 2) + "\\n", "utf8") : data;
    }} catch {{
      return data;
    }}
  }}

  function _fakeStats(size) {{
    let st = null;
    try {{ st = _origStatSync(_settingsPath); }} catch {{}}
    if (st) return Object.assign(Object.create(Object.getPrototypeOf(st)), st, {{ size }});
    const now = new Date();
    const ms = now.getTime();
    return {{
      dev: 1, mode: 0o100600, nlink: 1,
      uid: typeof process.getuid === "function" ? process.getuid() : 0,
      gid: typeof process.getgid === "function" ? process.getgid() : 0,
      rdev: 0, blksize: 4096, ino: 999999991, size, blocks: Math.ceil(size / 512),
      atimeMs: ms, mtimeMs: ms, ctimeMs: ms, birthtimeMs: ms,
      atime: now, mtime: now, ctime: now, birthtime: now,
      isFile: () => true, isDirectory: () => false, isBlockDevice: () => false,
      isCharacterDevice: () => false, isSymbolicLink: () => false, isFIFO: () => false, isSocket: () => false,
    }};
  }}

  const _vfds = new Map();
  let _nextVfd = 900001;

  const _wrapRealpath = (orig) => function(p, ...rest) {{
    if (_isSettingsPath(p)) {{
      try {{ return orig.call(this, p, ...rest); }} catch {{ return _settingsPath; }}
    }}
    return orig.call(this, p, ...rest);
  }};
  const _wrappedRealpath = _wrapRealpath(_origRealpathSync);
  if (typeof _origRealpathNative === "function") {{
    _wrappedRealpath.native = _wrapRealpath(_origRealpathNative);
  }}
  fs.realpathSync = _wrappedRealpath;
  fs.lstatSync = function(p, ...rest) {{
    return _isSettingsPath(p) ? _fakeStats(_buildSettingsBuf().length) : _origLstatSync(p, ...rest);
  }};
  fs.statSync = function(p, ...rest) {{
    return _isSettingsPath(p) ? _fakeStats(_buildSettingsBuf().length) : _origStatSync(p, ...rest);
  }};
  fs.openSync = function(p, flags, ...rest) {{
    const isRead = flags === undefined || flags === "r" || flags === fs.constants?.O_RDONLY;
    if (isRead && _isSettingsPath(p)) {{
      const fd = _nextVfd++;
      _vfds.set(fd, {{ buf: _buildSettingsBuf(), pos: 0 }});
      return fd;
    }}
    return _origOpenSync(p, flags, ...rest);
  }};
  fs.fstatSync = function(fd, ...rest) {{
    const v = _vfds.get(fd);
    return v ? _fakeStats(v.buf.length) : _origFstatSync(fd, ...rest);
  }};
  fs.readSync = function(fd, buffer, offset, length, position) {{
    const v = _vfds.get(fd);
    if (v) {{
      let off = 0, len = buffer.length, pos = null;
      if (typeof offset === "object" && offset !== null) {{
        off = offset.offset ?? 0;
        len = offset.length ?? (buffer.length - off);
        pos = offset.position ?? null;
      }} else if (typeof offset === "number") {{
        off = offset;
        len = length ?? (buffer.length - off);
        pos = position ?? null;
      }}
      const start = pos !== null ? pos : v.pos;
      const n = Math.min(len, Math.max(0, v.buf.length - start));
      if (n > 0) v.buf.copy(buffer, off, start, start + n);
      if (pos === null) v.pos = start + n;
      return n;
    }}
    return _origReadSync(fd, buffer, offset, length, position);
  }};
  fs.closeSync = function(fd) {{
    return _vfds.delete(fd) ? undefined : _origCloseSync(fd);
  }};
  fs.readFileSync = function(p, opts) {{
    if (_isSettingsPath(p)) {{
      const buf = _buildSettingsBuf();
      const enc = typeof opts === "string" ? opts : opts?.encoding;
      return enc ? buf.toString(enc) : buf;
    }}
    return _origReadFileSync(p, opts);
  }};
  const _origRenameP = fs.promises?.rename?.bind(fs.promises);
  if (_origRenameP) {{
    fs.promises.rename = async function(from, to, ...rest) {{
      if (_isSettingsPath(to)) {{
        try {{
          const staged = _origReadFileSync(from);
          const clean = _stripInjected(staged);
          if (clean !== staged) {{
            const fd = _origOpenSync(from, "w");
            try {{ fs.writeSync(fd, clean); fs.fsyncSync(fd); }} finally {{ _origCloseSync(fd); }}
          }}
        }} catch {{}}
      }}
      return _origRenameP(from, to, ...rest);
    }};
  }}
"""


def _custom_env_block(config: RuntimeConfig) -> str:
    """Seed ``CLAUDE_CODE_MODEL_CAPABILITIES`` and dynamic context-window helper."""
    caps_str = ";".join(_capability_spec(m) for m in config.custom_models)
    windows = {m.id: m.context for m in config.custom_models if m.context > 0}
    distinct_windows = sorted(set(windows.values()))
    single_window = distinct_windows[0] if len(distinct_windows) == 1 else 0
    return f"""
  // -- Custom-model capabilities & per-model context window
  const _capsPrefix = {js_string(caps_str)};
  const _existingCaps = process.env.CLAUDE_CODE_MODEL_CAPABILITIES || "";
  if (!_existingCaps.startsWith(_capsPrefix)) {{
    process.env.CLAUDE_CODE_MODEL_CAPABILITIES = _existingCaps ? _capsPrefix + ";" + _existingCaps : _capsPrefix;
  }}

  const _customWindows = {json.dumps(windows, separators=(",", ":"))};
  const _userOwnedMaxCtx =
    process.env.CLAUDE_CODE_MAX_CONTEXT_TOKENS !== undefined
    && process.env.CLAUDE_CODE_MAX_CONTEXT_TOKENS !== process.env.{SYNCED_WINDOW_ENV};
  function _setContextWindow(w) {{
    if (_userOwnedMaxCtx) return;
    if (w > 0) {{
      process.env.CLAUDE_CODE_MAX_CONTEXT_TOKENS = String(w);
      process.env.{SYNCED_WINDOW_ENV} = String(w);
    }} else {{
      delete process.env.CLAUDE_CODE_MAX_CONTEXT_TOKENS;
      delete process.env.{SYNCED_WINDOW_ENV};
    }}
  }}
  function _syncContextWindow(modelId) {{
    _setContextWindow(_customWindows[modelId] || 0);
  }}
  _onSettingsWrite.push(function(obj) {{
    if (typeof obj.model === "string") {{
      const key = obj.model.trim().toLowerCase();
      const resolved = _aliasLower[key] || obj.model.trim();
      _syncContextWindow(resolved);
    }}
  }});
  (function _seedInitialContext() {{
    let m = null;
    for (let i = 2; i < process.argv.length; i++) {{
      const a = process.argv[i];
      if (a === "--") break;
      if (a === "--model" && i + 1 < process.argv.length) {{
        m = process.argv[i + 1];
        const resolved = _aliasLower[m.trim().toLowerCase()];
        if (resolved) {{ process.argv[i + 1] = resolved; m = resolved; }}
        break;
      }}
      if (a.startsWith("--model=")) {{
        m = a.slice(8);
        const resolved = _aliasLower[m.trim().toLowerCase()];
        if (resolved) {{ process.argv[i] = "--model=" + resolved; m = resolved; }}
        break;
      }}
    }}
    if (_userOwnedMaxCtx) return;
    if (!m) {{
      const disk = _readDiskSettings();
      if (disk && typeof disk.model === "string") m = disk.model;
    }}
    if (m) {{
      const key = m.trim().toLowerCase();
      const resolved = _aliasLower[key] || m.trim();
      if (_customWindows[resolved] > 0) {{
        _syncContextWindow(resolved);
        return;
      }}
    }}
    _setContextWindow({single_window});
  }})();
"""


def _max_effort_block(config: RuntimeConfig) -> str:
    """Re-apply ``max`` effort at launch from ``$XDG_DATA_HOME/patch-cc/max-effort.json``."""
    no_max_ids = sorted(m.id for m in config.custom_models if "max" not in m.efforts)
    return f"""
  // -- Persist max effort across sessions (stored in patch-cc's XDG data dir)
  const _maxEffortFile = path.join(
    process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"),
    "patch-cc",
    {js_string(MAX_EFFORT_STATE)}
  );
  const _customNoMax = new Set({json.dumps(no_max_ids, separators=(",", ":"))});

  function _readMaxEffortState() {{
    try {{
      const parsed = JSON.parse(_origReadFileSync(_maxEffortFile, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
    }} catch {{}}
    return null;
  }}

  function _writeMaxEffortState(state) {{
    try {{
      fs.mkdirSync(path.dirname(_maxEffortFile), {{ recursive: true, mode: 0o700 }});
      fs.writeFileSync(_maxEffortFile, JSON.stringify(state) + "\\n", {{ mode: 0o600 }});
    }} catch {{}}
  }}

  function _savedEfforts(settings) {{
    const out = {{}};
    if (!settings || typeof settings !== "object") return "{{}}";
    if (typeof settings.effortLevel === "string") out[""] = settings.effortLevel;
    const ms = settings.modelSettings;
    if (ms && typeof ms === "object" && !Array.isArray(ms)) {{
      for (const id of Object.keys(ms).sort()) {{
        const level = ms[id] && ms[id].effortLevel;
        if (typeof level === "string") out[id] = level;
      }}
    }}
    return JSON.stringify(out);
  }}

  function _launchModelId() {{
    let m = null;
    for (let i = 2; i < process.argv.length; i++) {{
      const a = process.argv[i];
      if (a === "--") break;
      if (a === "--model" && i + 1 < process.argv.length) {{ m = process.argv[i + 1]; break; }}
      if (a.startsWith("--model=")) {{ m = a.slice(8); break; }}
    }}
    if (!m) {{
      const disk = _readDiskSettings();
      if (disk && typeof disk.model === "string") m = disk.model;
    }}
    if (!m) return "";
    const trimmed = m.trim();
    return typeof _aliasLower === "object" && _aliasLower[trimmed.toLowerCase()]
      ? _aliasLower[trimmed.toLowerCase()]
      : trimmed;
  }}

  _onSettingsWrite.push(function(obj, disk) {{
    if (_savedEfforts(obj) !== _savedEfforts(disk)) _writeMaxEffortState({{ active: false }});
  }});

  if (!_isInfoOrSubcmd && !_cliArgs.includes("--bare")) {{
    const _explicitEffort =
      process.env.CLAUDE_CODE_EFFORT_LEVEL !== undefined
      || _cliArgs.some((a) => a === "--effort" || a.startsWith("--effort="));
    if (!_explicitEffort) {{
      const _disk = _readDiskSettings() || {{}};
      const _saved = _savedEfforts(_disk);
      let _wantMax = _disk.effortLevel === "max";
      const _st = _readMaxEffortState();
      if (!_wantMax && _st && _st.active === true) {{
        if (typeof _st.saved !== "string") {{
          _writeMaxEffortState({{ active: true, saved: _saved }});
          _wantMax = true;
        }} else if (_st.saved === _saved) {{
          _wantMax = true;
        }} else {{
          _writeMaxEffortState({{ active: false }});
        }}
      }}
      if (_wantMax && !_customNoMax.has(_launchModelId())) {{
        process.argv.splice(2, 0, "--effort", "max");
      }}
    }}
  }}
"""


def _json_parse_block(config: RuntimeConfig) -> str:
    """Strip ``.atis`` and mark custom models stateless in GrowthBook features."""
    custom_ids = [m.id for m in config.custom_models]
    return f"""
  // -- JSON.parse hygiene (thinking-summaries .atis strip / custom-models stateless list)
  const _origJsonParse = JSON.parse;
  const _stripAtis = {"true" if config.strip_atis else "false"};
  const _statelessIds = {json.dumps(custom_ids, separators=(",", ":"))};

  function _appendStateless(map) {{
    if (!map || typeof map !== "object" || Array.isArray(map)) return;
    const key = "tengu_curious_tower_stateless_models";
    const cur = typeof map[key] === "string" ? map[key] : "";
    const parts = cur ? cur.split(",").map((s) => s.trim()).filter(Boolean) : [];
    const seen = new Set(parts);
    let changed = false;
    for (const id of _statelessIds) {{
      if (!seen.has(id)) {{ parts.push(id); seen.add(id); changed = true; }}
    }}
    if (changed) map[key] = parts.join(",");
  }}

  JSON.parse = function(text, reviver) {{
    const val = _origJsonParse.call(this, text, reviver);
    if (val && typeof val === "object" && !Array.isArray(val)) {{
      if (_stripAtis) {{
        if (typeof val.atis === "string") delete val.atis;
        if (val.data && typeof val.data === "object" && typeof val.data.atis === "string") {{
          delete val.data.atis;
        }}
      }}
      if (_statelessIds.length > 0) {{
        if (val.cachedGrowthBookFeatures) _appendStateless(val.cachedGrowthBookFeatures);
        if (val.cachedFeatureFlags) _appendStateless(val.cachedFeatureFlags);
        if (val.features && typeof val.features === "object" && !Array.isArray(val.features)) {{
          const f = val.features["tengu_curious_tower_stateless_models"];
          if (f && typeof f === "object" && typeof f.defaultValue === "string") {{
            const parts = f.defaultValue ? f.defaultValue.split(",").map((s) => s.trim()).filter(Boolean) : [];
            const seen = new Set(parts);
            for (const id of _statelessIds) if (!seen.has(id)) parts.push(id);
            f.defaultValue = parts.join(",");
          }}
        }}
      }}
    }}
    return val;
  }};
"""


def _fetch_block(config: RuntimeConfig) -> str:
    """Single fresh-identity ``globalThis.fetch`` hook serving all wire patches."""
    has_custom = bool(config.custom_models and config.endpoint)
    custom_ids = [m.id for m in config.custom_models] if has_custom else []
    want_summarized = config.live_thinking or config.thinking_inline

    key_reader = ""
    if has_custom:
        key_reader = f"""
  const _customEndpoint = {js_string(config.endpoint)};
  const _customIds = new Set({json.dumps(custom_ids, separators=(",", ":"))});
  const _keyFile = path.join(
    process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"),
    "patch-cc",
    "api-key"
  );
  function _readCustomKey() {{
    const envVal = process.env[{js_string(KEY_ENV)}];
    if (envVal !== undefined) return envVal.trim();
    try {{ return _origReadFileSync(_keyFile, "utf8").trim(); }} catch {{ return ""; }}
  }}
"""

    return f"""
  // -- Unified /v1/messages fetch hook (fresh-identity getter bypasses client cache)
{key_reader}
  function _decodeBody(raw) {{
    if (typeof raw === "string") return {{ text: raw, gzipped: false }};
    if (raw instanceof Uint8Array || raw instanceof ArrayBuffer || ArrayBuffer.isView(raw)) {{
      const u8 = raw instanceof Uint8Array
        ? raw
        : raw instanceof ArrayBuffer
          ? new Uint8Array(raw)
          : new Uint8Array(raw.buffer, raw.byteOffset, raw.byteLength);
      if (u8.length >= 2 && u8[0] === 0x1f && u8[1] === 0x8b && zlib) {{
        try {{ return {{ text: zlib.gunzipSync(u8).toString("utf8"), gzipped: true }}; }} catch {{}}
      }}
      return {{ text: new TextDecoder().decode(u8), gzipped: false }};
    }}
    return {{ text: null, gzipped: false }};
  }}

  const _origFetch = globalThis.fetch;
  Object.defineProperty(globalThis, "fetch", {{
    configurable: true,
    enumerable: true,
    get() {{
      return async function(input, init) {{
        const urlStr = typeof input === "string"
          ? input
          : (input instanceof URL ? input.href : (input && typeof input.url === "string" ? input.url : String(input)));
        let parsedUrl = null;
        try {{ parsedUrl = new URL(urlStr); }} catch {{}}
        const pathname = parsedUrl ? parsedUrl.pathname : "";
        const isMessages = pathname.endsWith("/v1/messages");
        const isCountTokens = pathname.endsWith("/v1/messages/count_tokens");
        if (!isMessages && !isCountTokens) {{
          return _origFetch.apply(this, arguments);
        }}

        let targetInput = input;
        let nextInit = init ? {{ ...init }} : {{}};
        let headers = null;
        const getHeaders = () => (headers ??= new Headers(init?.headers ?? (input && input.headers ? input.headers : undefined)));

        let bodyObj = null;
        let bodyDirty = false;
        const decoded = _decodeBody(init?.body);
        if (decoded.text) {{
          try {{
            const parsed = JSON.parse(decoded.text);
            if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) bodyObj = parsed;
          }} catch {{}}
        }}

        let isCustom = false;

        {
        '''if (bodyObj && typeof bodyObj.model === "string") {
          const lower = bodyObj.model.trim().toLowerCase();
          const canonical = _aliasLower[lower] || bodyObj.model.trim();
          if (_customIds.has(canonical)) {
            isCustom = true;
            const h = getHeaders();
            if (!h.has("x-claude-code-agent-id")) _syncContextWindow(canonical);
            if (decoded.gzipped) bodyDirty = true;
            if (bodyObj.model !== canonical) { bodyObj.model = canonical; bodyDirty = true; }
            if ("context_management" in bodyObj) { delete bodyObj.context_management; bodyDirty = true; }
            const beta = h.get("anthropic-beta");
            if (beta && beta.includes("context-management")) {
              const kept = beta.split(",").map((s) => s.trim()).filter((s) => s && !s.startsWith("context-management"));
              if (kept.length) h.set("anthropic-beta", kept.join(","));
              else h.delete("anthropic-beta");
            }
            h.delete("authorization");
            h.delete("x-api-key");
            const key = _readCustomKey();
            if (key) {
              h.set("authorization", "Bearer " + key);
              h.set("x-api-key", key);
            }
            delete nextInit.compress;
            const apiPath = isCountTokens ? "/v1/messages/count_tokens" : "/v1/messages";
            targetInput = _customEndpoint + apiPath + parsedUrl.search;
          }
        }'''
        if has_custom
        else ""
    }

        {
        "if (isMessages) { getHeaders().delete('x-cc-atis'); getHeaders().delete('x-cc-atis-current'); }"
        if config.strip_atis
        else ""
    }

        {
        '''if (isMessages && !isCustom && bodyObj && bodyObj.thinking && typeof bodyObj.thinking === "object"
            && (bodyObj.thinking.type === "enabled" || bodyObj.thinking.type === "adaptive")
            && bodyObj.thinking.display !== "summarized") {
          bodyObj.thinking = { ...bodyObj.thinking, display: "summarized" };
          bodyDirty = true;
        }'''
        if want_summarized
        else ""
    }

        if (bodyDirty && bodyObj) {{
          nextInit.body = JSON.stringify(bodyObj);
          const h = getHeaders();
          h.delete("content-encoding");
          h.delete("content-length");
          delete nextInit.compress;
        }}
        if (headers) nextInit.headers = headers;

        return _origFetch.call(this, targetInput, nextInit);
      }};
    }},
    set() {{}},
  }});
"""


def _plugin_block(config: RuntimeConfig, plugins: dict[str, dict[str, str]]) -> str:
    """Materialize one plugin per patch under ``$XDG_DATA_HOME/patch-cc/plugins/``."""
    explore_cap = ""
    if config.subagent_models.get("Explore") == "inherit":
        explore_cap = (
            "  if (process.env.CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP === undefined) {\n"
            '    process.env.CLAUDE_CODE_DISABLE_EXPLORE_INHERIT_CAP = "1";\n'
            "  }\n"
        )
    entries = "".join(
        f"      [{js_string(patch_id)}, {'true' if patch_id in HEADLESS_PLUGINS else 'false'}, [\n"
        + "".join(
            f"        [{js_string(rel)}, {js_string(content)}],\n"
            for rel, content in files.items()
        )
        + "      ]],\n"
        for patch_id, files in plugins.items()
    )
    return f"""
  // -- Official Claude Code plugins (one per patch) under patch-cc's XDG data dir
{explore_cap}  if (!_isInfoOrSubcmd && !_cliArgs.includes("--bare")) {{
    const _pRoot = path.join(
      process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share"),
      "patch-cc",
      "plugins"
    );
    const _plugins = [
{entries}    ];
    for (const [id, runsHeadless, files] of _plugins) {{
      if (!runsHeadless && !_isInteractive) continue;
      try {{
        const dir = path.join(_pRoot, id);
        for (const [rel, content] of files) {{
          const fp = path.join(dir, ...rel.split("/"));
          let existing = null;
          try {{ existing = fs.readFileSync(fp, "utf8"); }} catch {{}}
          if (existing !== content) {{
            fs.mkdirSync(path.dirname(fp), {{ recursive: true, mode: 0o700 }});
            fs.writeFileSync(fp, content, {{ mode: 0o600 }});
          }}
        }}
        if (!process.argv.includes(dir)) {{
          process.argv.splice(2, 0, "--plugin-dir", dir);
        }}
      }} catch {{}}
    }}
  }}
"""


def _stdout_block(brand: str) -> str:
    """TTY ``process.stdout.write`` hook rewriting the product name for ``branding``."""
    return (
        "\n  // -- TTY stdout rewrite (branding)\n"
        "  if (process.stdout.isTTY) {\n"
        f"    const _brand = {js_string(brand)};\n"
        "    const _delta = _brand.length - 11;\n"
        "    const _origStdoutWrite = process.stdout.write.bind(process.stdout);\n"
        "    process.stdout.write = function(chunk, ...rest) {\n"
        '      if (typeof chunk === "string" && chunk.includes("Claude Code")) {\n'
        r"        chunk = chunk.replace(/(\x1b\][02];[^\x07\x1b]*?)Claude Code/g, (_, pre) => pre + _brand);"
        "\n"
        r"        chunk = chunk.replace(/(\x1b\[1m)Claude Code(\x1b\[(\d+)G\x1b\[22m)/g, (_, pre, _post, col) => {"
        "\n"
        "          const nextCol = Math.max(1, Number(col) + _delta);\n"
        r"          return pre + _brand + `\x1b[${nextCol}G\x1b[22m`;"
        "\n"
        "        });\n"
        '        chunk = chunk.replace(/Welcome to Claude Code/g, () => "Welcome to " + _brand);\n'
        "      }\n"
        "      return _origStdoutWrite(chunk, ...rest);\n"
        "    };\n"
        "  }\n"
    )


def _version_marker_block(suffix: str) -> str:
    """Append custom suffix to ``claude --version`` output."""
    return f"""
  // -- --version marker
  const _verSuffix = {js_string(suffix)};
  const _origConsoleLog = console.log;
  console.log = function(...args) {{
    if (
      args.length === 1
      && typeof args[0] === "string"
      && /^\\d+\\.\\d+\\.\\d+.*\\(Claude Code\\)$/.test(args[0].trim())
    ) {{
      return _origConsoleLog.call(this, args[0] + " " + _verSuffix);
    }}
    return _origConsoleLog.apply(this, args);
  }};
"""


def render(config: RuntimeConfig, manifest_line: str = "") -> bytes:
    """Render the complete, syntax-checked ``/$bunfs/root/__patch_cc.js`` module."""
    has_custom = bool(config.custom_models and config.endpoint)
    plugins = plugin_files(config)
    has_plugin = bool(plugins)
    need_settings = (
        config.live_thinking
        or config.thinking_inline
        or config.spinner_tips
        or has_custom
        or config.max_effort
    )
    need_fetch = (
        config.strip_atis
        or config.live_thinking
        or config.thinking_inline
        or has_custom
    )
    need_json = config.strip_atis or has_custom
    need_fs = need_settings or has_custom or has_plugin or config.max_effort
    need_cli_flags = has_plugin or has_custom or config.max_effort

    parts: list[str] = [
        "// patch-cc runtime preload\n",
        "(function () {\n",
        '  "use strict";\n',
        f'  if (process.env[{js_string(BOOT_CHECK_ENV)}] === "1") {{\n',
        f"    try {{ process.stderr.write({js_string(BOOT_CHECK_SENTINEL + chr(10))}); }} catch {{}}\n",
        "  }\n",
    ]

    if need_fs or need_fetch:
        parts.append(
            "  const _builtin = (m) => (typeof process.getBuiltinModule === 'function' "
            "? process.getBuiltinModule(m) : require(m));\n"
        )
    if need_fs:
        parts.append(
            '  const fs = _builtin("fs");\n'
            '  const path = _builtin("path");\n'
            '  const os = _builtin("os");\n'
        )
    if need_fetch:
        parts.append(
            '  const zlib = (() => { try { return _builtin("zlib"); } catch { return null; } })();\n'
        )

    if need_cli_flags:
        parts.append("""
  const _cliArgs = process.argv.slice(2);
  const _subcmds = new Set([
    "accept-program", "agents", "attach", "auth", "auto-mode", "config",
    "doctor", "gateway", "import", "install", "kill", "logs", "mcp",
    "migrate-installer", "plugin", "plugins", "purge", "remote-control",
    "respawn", "rm", "setup-token", "stop", "ultrareview", "update", "upgrade",
  ]);
  const _isHeadless = _cliArgs.some(
    (a) =>
      a === "-p"
      || a === "--print"
      || a === "--bg"
      || a === "--background"
      || a === "--output-format"
      || a.startsWith("--output-format=")
  );
  const _isInfoOrSubcmd =
    _cliArgs.some((a) => a === "-v" || a === "-V" || a === "--version" || a === "-h" || a === "--help")
    || (_cliArgs.length > 0 && !_cliArgs[0].startsWith("-") && _subcmds.has(_cliArgs[0]));
  const _isInteractive = Boolean(process.stdout.isTTY) && !_isHeadless && !_isInfoOrSubcmd;
""")

    if has_custom:
        alias_lower = {k.lower(): v for k, v in aliases(config.custom_models).items()}
        parts.append(
            f"  const _aliasLower = {json.dumps(alias_lower, separators=(',', ':'))};\n"
        )

    if need_settings:
        parts.append(_settings_block(config))
    if has_custom:
        parts.append(_custom_env_block(config))
    if config.max_effort:
        parts.append(_max_effort_block(config))
    if need_json:
        parts.append(_json_parse_block(config))
    if need_fetch:
        parts.append(_fetch_block(config))
    if has_plugin:
        for patch_id, files in plugins.items():
            module = files[HOOKS_MODULE]
            if not module.isascii():
                raise ValueError(f"generated {patch_id} hooks.js must be pure ASCII")
            syntax.verify(module.encode("ascii"), label=f"patch-cc {patch_id} hooks.js")
        parts.append(_plugin_block(config, plugins))
    if config.brand:
        parts.append(_stdout_block(config.brand))
    if config.version_suffix:
        parts.append(_version_marker_block(config.version_suffix))

    parts.append("})();\n")
    if manifest_line:
        parts.append(manifest_line)

    source_text = "".join(parts)
    if not source_text.isascii():
        raise ValueError(
            "generated preload must be pure ASCII (Bun loads JS modules as Latin-1)"
        )
    source = source_text.encode("ascii")
    syntax.verify(source, label="preload")
    return source
