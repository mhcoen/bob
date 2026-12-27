"""Extract visual design details from images with a vision model."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestra.config import load_config
from orchestra.registry.registry import BUILTIN_MODEL_IDENTIFIERS

from duplo import claude_cli, codex_cli
from duplo.diagnostics import record_failure
from duplo.parsing import extract_json

_SYSTEM = """\
You are a visual design analyst. Given screenshot(s) of a product, extract
concrete visual design details that a developer would need to recreate the UI.

Return ONLY a JSON object with these fields:
  "colors" – object with keys: primary, secondary, background, text, accent,
             each a hex color string (e.g. "#1a73e8"). Include any other
             notable colors as additional keys.
  "fonts"  – object with keys: headings, body, mono (if applicable). Each
             value is a string describing the font family and approximate
             size (e.g. "Inter or similar sans-serif, ~16px body").
  "spacing" – object describing padding/margin patterns: content_padding,
              section_gap, element_gap. Values are approximate CSS-like
              strings (e.g. "16px", "24px 32px").
  "layout" – object with keys: navigation (top/side/bottom/none), sidebar
             (left/right/none), content_width (narrow/medium/wide/full),
             grid (description of grid/flex patterns observed).
  "components" – array of objects, each with "name" (e.g. "card", "button",
                 "input field") and "style" (brief description of visual
                 style: border-radius, shadows, borders, etc.).

Be specific about what you see. Use hex colors, approximate pixel sizes,
and concrete descriptions. If you cannot determine a value, use "unknown".
"""

_PROMPT = "Analyse the attached screenshot(s) and return ONLY the JSON object as described."

_MAX_IMAGES = 10


@dataclass
class DesignRequirements:
    """Visual design requirements extracted from reference images."""

    colors: dict[str, str] = field(default_factory=dict)
    fonts: dict[str, str] = field(default_factory=dict)
    spacing: dict[str, str] = field(default_factory=dict)
    layout: dict[str, str] = field(default_factory=dict)
    components: list[dict[str, str]] = field(default_factory=list)
    source_images: list[str] = field(default_factory=list)
    reader: str = ""
    error: str = ""


VISION_ROLE = "vision"


def _readers() -> list[tuple[str, Any, type[Exception], dict[str, str]]]:
    """Choose which model reads the images.

    A ``vision`` role in the Orchestra config (``~/.orchestra/config.json``
    or the project's ``.orchestra/config.json``) names the one model to
    use, in the same form as every other role. Without it, GPT through
    Codex reads first and Claude reads if that call fails.

    Raises:
        ValueError: If the ``vision`` role names a model that cannot be
            sent images.
    """
    codex = (codex_cli.query_with_images, codex_cli.CodexCliError)
    claude = (claude_cli.query_with_images, claude_cli.ClaudeCliError)
    binding = load_config(project_dir=Path.cwd()).roles.get(VISION_ROLE)
    if binding is None:
        return [("GPT (Codex)", *codex, {}), ("Claude", *claude, {})]

    adapter, model = binding.adapter, binding.model
    if adapter is None:
        known = BUILTIN_MODEL_IDENTIFIERS.get(model or "")
        if known is None:
            raise ValueError(
                f"The {VISION_ROLE} role names the unknown model {model!r}."
                " Choose a model that can read images."
            )
        adapter, model = known.adapter, known.model
    chosen = {"model": model} if model else {}
    if adapter in ("codex_text", "codex_agent"):
        return [(f"{model or 'GPT'} (Codex)", *codex, chosen)]
    if adapter in ("claude_code_text", "claude_code_agent"):
        return [(f"{model or 'Claude'} (Claude Code)", *claude, chosen)]
    raise ValueError(
        f"The {VISION_ROLE} role uses {adapter}, which cannot be sent images."
        " Choose a Codex or Claude Code model that can read images."
    )


def extract_design(images: list[Path]) -> DesignRequirements:
    """Analyse reference images and extract visual design requirements.

    Makes one vision request with up to ``_MAX_IMAGES`` images attached.
    ``_readers`` chooses the model. A set ``vision`` role is used alone.
    Otherwise GPT through Codex reads first and Claude reads if that fails.

    Args:
        images: Paths to reference image files (PNG, JPG, GIF, WEBP).

    Returns:
        A :class:`DesignRequirements` with extracted visual details. When
        nothing could be extracted, the fields are empty and ``error``
        says why. The reason is also written to the diagnostics log.
    """
    if not images:
        return DesignRequirements()

    to_send = [Path(p) for p in images[:_MAX_IMAGES]]
    source_names = [img.name for img in to_send]

    def failed(reason: str) -> DesignRequirements:
        record_failure(
            "design_extractor:extract_design",
            "llm",
            reason,
            context={"images": source_names},
        )
        return DesignRequirements(source_images=source_names, error=reason)

    missing = [str(p) for p in to_send if not p.is_file()]
    if missing:
        return failed(f"image file not found: {', '.join(missing)}")

    try:
        readers = _readers()
    except ValueError as exc:
        return failed(str(exc))

    reasons: list[str] = []
    for reader, call, error_type, model in readers:
        try:
            raw = call(_PROMPT, to_send, system=_SYSTEM, call_site="design_extractor", **model)
        except error_type as exc:
            reasons.append(f"{reader}: {exc}")
            continue
        result = _parse_design(raw)
        if result.colors or result.fonts or result.layout:
            result.source_images = source_names
            result.reader = reader
            if reasons:
                # Another reader answered. Keep why the first one could not.
                record_failure(
                    "design_extractor:extract_design",
                    "llm",
                    f"{reader} read the images after an earlier failure. " + "; ".join(reasons),
                    context={"images": source_names},
                )
            return result
        reasons.append(f"{reader}: the answer held no design details")
    return failed("; ".join(reasons))


def _parse_design(raw: str) -> DesignRequirements:
    """Parse Claude's JSON response into a DesignRequirements.

    Tolerates markdown code fences and leading/trailing prose
    wrapping the JSON.
    Returns an empty DesignRequirements if parsing fails.
    """
    text = extract_json(raw)

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return DesignRequirements()

    if not isinstance(data, dict):
        return DesignRequirements()

    colors = data.get("colors", {})
    fonts = data.get("fonts", {})
    spacing = data.get("spacing", {})
    layout = data.get("layout", {})
    return DesignRequirements(
        colors=colors if isinstance(colors, dict) else {},
        fonts=fonts if isinstance(fonts, dict) else {},
        spacing=spacing if isinstance(spacing, dict) else {},
        layout=layout if isinstance(layout, dict) else {},
        components=comps if isinstance((comps := data.get("components", [])), list) else [],
    )


def format_design_section(design: DesignRequirements) -> str:
    """Format design requirements as a Markdown section for PLAN.md.

    Returns an empty string if the design has no extracted data.
    """
    if not design.colors and not design.fonts and not design.layout:
        return ""

    lines = ["## Visual Design Requirements", ""]

    if design.colors:
        lines.append("### Colors")
        for key, val in design.colors.items():
            lines.append(f"- **{key}**: `{val}`")
        lines.append("")

    if design.fonts:
        lines.append("### Typography")
        for key, val in design.fonts.items():
            lines.append(f"- **{key}**: {val}")
        lines.append("")

    if design.spacing:
        lines.append("### Spacing")
        for key, val in design.spacing.items():
            lines.append(f"- **{key}**: {val}")
        lines.append("")

    if design.layout:
        lines.append("### Layout")
        for key, val in design.layout.items():
            lines.append(f"- **{key}**: {val}")
        lines.append("")

    if design.components:
        lines.append("### Component Styles")
        for comp in design.components:
            if not isinstance(comp, dict):
                continue
            name = comp.get("name", "unknown")
            style = comp.get("style", "")
            lines.append(f"- **{name}**: {style}")
        lines.append("")

    return "\n".join(lines)


def format_design_block(design: DesignRequirements) -> str:
    """Produce the markdown body for the AUTO-GENERATED block in SPEC.md.

    Same content as :func:`format_design_section` but without the
    ``## Visual Design Requirements`` heading, so the caller can wrap
    it in ``<!-- BEGIN AUTO-GENERATED --> ... <!-- END AUTO-GENERATED -->``.

    Returns an empty string when the design has no extracted data.
    """
    section = format_design_section(design)
    if not section:
        return ""
    # Strip the "## Visual Design Requirements" heading and the blank
    # line that follows it.
    lines = section.splitlines()
    body_start = 0
    for i, line in enumerate(lines):
        if line.startswith("## "):
            body_start = i + 1
            break
    # Skip any leading blank lines after the heading.
    while body_start < len(lines) and not lines[body_start].strip():
        body_start += 1
    return "\n".join(lines[body_start:])
