"""Tests for duplo.design_extractor."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from duplo import codex_cli
from duplo.codex_cli import CodexCliError
from duplo.design_extractor import (
    DesignRequirements,
    _parse_design,
    extract_design,
    format_design_block,
    format_design_section,
)


# Minimal valid 1x1 PNG bytes for test images.
_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def _no_global_config(tmp_path, monkeypatch):
    """Keep the user's own Orchestra config out of these tests."""
    monkeypatch.setattr("orchestra.config.global_config_path", lambda: tmp_path / "none.json")


def _make_image(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_bytes(_PNG_BYTES)
    return path


def _sample_response() -> dict:
    return {
        "colors": {"primary": "#1a73e8", "background": "#ffffff", "text": "#333333"},
        "fonts": {"headings": "Inter Bold, ~24px", "body": "Inter, ~16px"},
        "spacing": {"content_padding": "24px", "section_gap": "32px"},
        "layout": {
            "navigation": "top",
            "sidebar": "none",
            "content_width": "wide",
        },
        "components": [
            {"name": "button", "style": "rounded corners 8px, blue fill, white text"},
            {"name": "card", "style": "white bg, 1px border #e0e0e0, 4px shadow"},
        ],
    }


class TestParseDesign:
    def test_parses_valid_json(self):
        raw = json.dumps(_sample_response())
        result = _parse_design(raw)
        assert result.colors["primary"] == "#1a73e8"
        assert result.fonts["body"] == "Inter, ~16px"
        assert result.layout["navigation"] == "top"
        assert len(result.components) == 2

    def test_strips_json_code_fence(self):
        raw = "```json\n" + json.dumps(_sample_response()) + "\n```"
        result = _parse_design(raw)
        assert result.colors["primary"] == "#1a73e8"

    def test_strips_plain_code_fence(self):
        raw = "```\n" + json.dumps({"colors": {"bg": "#fff"}}) + "\n```"
        result = _parse_design(raw)
        assert result.colors["bg"] == "#fff"

    def test_extracts_json_preceded_by_prose(self):
        raw = "Here is the design analysis:\n\n" + json.dumps(_sample_response())
        result = _parse_design(raw)
        assert result.colors["primary"] == "#1a73e8"
        assert result.layout["navigation"] == "top"

    def test_extracts_json_with_prose_and_fences(self):
        raw = (
            "Here is the analysis:\n\n```json\n"
            + json.dumps(_sample_response())
            + "\n```\n\nLet me know if you need more."
        )
        result = _parse_design(raw)
        assert result.colors["primary"] == "#1a73e8"

    def test_returns_empty_on_invalid_json(self):
        result = _parse_design("not json at all")
        assert result.colors == {}
        assert result.fonts == {}

    def test_returns_empty_on_json_array(self):
        result = _parse_design("[]")
        assert result.colors == {}

    def test_handles_missing_keys(self):
        raw = json.dumps({"colors": {"primary": "#000"}})
        result = _parse_design(raw)
        assert result.colors == {"primary": "#000"}
        assert result.fonts == {}
        assert result.components == []


_CODEX = "duplo.design_extractor.codex_cli.query_with_images"
_CLAUDE = "duplo.design_extractor.claude_cli.query_with_images"


class TestExtractDesign:
    def test_returns_empty_for_no_images(self):
        result = extract_design([])
        assert isinstance(result, DesignRequirements)
        assert result.colors == {}

    def test_gpt_reads_the_attached_images(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        img = _make_image(tmp_path, "shot.png")
        with patch(_CODEX, return_value=json.dumps(_sample_response())) as codex:
            with patch(_CLAUDE) as claude:
                result = extract_design([img])
        assert codex.call_args.args[1] == [img]
        claude.assert_not_called()
        assert result.colors["primary"] == "#1a73e8"
        assert result.source_images == ["shot.png"]
        assert result.reader == "GPT (Codex)"
        assert result.error == ""

    def test_limits_to_max_images(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        images = [_make_image(tmp_path, f"img{i}.png") for i in range(15)]
        with patch(_CODEX, return_value=json.dumps(_sample_response())) as codex:
            result = extract_design(images)
        assert len(codex.call_args.args[1]) == 10
        assert len(result.source_images) == 10

    def test_claude_reads_when_gpt_fails(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        img = _make_image(tmp_path, "shot.png")
        with patch(_CODEX, side_effect=CodexCliError("codex CLI not found")):
            with patch(_CLAUDE, return_value=json.dumps(_sample_response())):
                result = extract_design([img])
        assert result.reader == "Claude"
        assert result.colors["primary"] == "#1a73e8"
        assert "codex CLI not found" in (tmp_path / ".duplo/errors.jsonl").read_text()

    def test_failure_names_the_reason(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        img = _make_image(tmp_path, "shot.png")
        with patch(_CODEX, side_effect=CodexCliError("codex exited with code 1: boom")):
            with patch(_CLAUDE, return_value="not json"):
                result = extract_design([img])
        assert result.colors == {}
        assert "boom" in result.error
        assert "Claude: the answer held no design details" in result.error
        assert "boom" in (tmp_path / ".duplo/errors.jsonl").read_text()

    def test_missing_image_is_reported(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch(_CODEX) as codex:
            result = extract_design([tmp_path / "gone.png"])
        codex.assert_not_called()
        assert "image file not found" in result.error


class TestVisionRole:
    def _config(self, tmp_path, binding):
        path = tmp_path / ".orchestra"
        path.mkdir()
        (path / "config.json").write_text(json.dumps({"roles": {"vision": binding}}))

    def test_chosen_claude_model_reads_alone(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._config(tmp_path, {"adapter": "claude_code_text", "model": "opus"})
        img = _make_image(tmp_path, "shot.png")
        with patch(_CODEX) as codex:
            with patch(_CLAUDE, return_value=json.dumps(_sample_response())) as claude:
                result = extract_design([img])
        codex.assert_not_called()
        assert claude.call_args.kwargs["model"] == "opus"
        assert result.reader == "opus (Claude Code)"

    def test_model_that_cannot_take_images_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        self._config(tmp_path, {"adapter": "mock_model", "model": "x"})
        img = _make_image(tmp_path, "shot.png")
        with patch(_CODEX) as codex, patch(_CLAUDE) as claude:
            result = extract_design([img])
        codex.assert_not_called()
        claude.assert_not_called()
        assert "cannot be sent images" in result.error


class TestCodexImageCommand:
    def test_attaches_each_image_as_image_input(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        img = _make_image(tmp_path, "shot.png")
        seen = {}

        def fake_run_session(cmd, cwd, **kwargs):
            seen["cmd"] = cmd
            seen["stdin"] = kwargs["stdin_bytes"]
            out = cmd[cmd.index("--output-last-message") + 1]
            Path(out).write_text("answer", encoding="utf-8")
            return "", 0

        with patch("duplo.codex_cli.run_session", side_effect=fake_run_session):
            with patch("duplo.codex_cli.build_session_env", return_value={}):
                answer = codex_cli.query_with_images("describe", [img], system="sys")
        assert answer == "answer"
        assert f"--image={img.resolve()}" in seen["cmd"]
        assert seen["cmd"].index("exec") < seen["cmd"].index(f"--image={img.resolve()}")
        assert seen["stdin"] == b"sys\n\ndescribe"

    def test_failed_run_raises_with_output(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        img = _make_image(tmp_path, "shot.png")
        with patch("duplo.codex_cli.run_session", return_value=("not signed in", 1)):
            with patch("duplo.codex_cli.build_session_env", return_value={}):
                with pytest.raises(CodexCliError, match="not signed in"):
                    codex_cli.query_with_images("describe", [img])


class TestFormatDesignSection:
    def test_formats_full_design(self):
        design = DesignRequirements(
            colors={"primary": "#1a73e8", "background": "#ffffff"},
            fonts={"headings": "Inter Bold, ~24px"},
            spacing={"content_padding": "24px"},
            layout={"navigation": "top"},
            components=[{"name": "button", "style": "rounded 8px"}],
        )
        result = format_design_section(design)
        assert "## Visual Design Requirements" in result
        assert "`#1a73e8`" in result
        assert "Inter Bold" in result
        assert "content_padding" in result
        assert "navigation" in result
        assert "button" in result

    def test_returns_empty_for_empty_design(self):
        design = DesignRequirements()
        assert format_design_section(design) == ""

    def test_includes_only_available_sections(self):
        design = DesignRequirements(colors={"primary": "#000"})
        result = format_design_section(design)
        assert "### Colors" in result
        assert "### Typography" not in result
        assert "### Spacing" not in result

    def test_formats_components_correctly(self):
        design = DesignRequirements(
            colors={"primary": "#000"},
            components=[
                {"name": "card", "style": "white bg, shadow"},
                {"name": "input", "style": "border 1px gray"},
            ],
        )
        result = format_design_section(design)
        assert "**card**" in result
        assert "**input**" in result


class TestFormatDesignBlock:
    def test_returns_body_without_heading(self):
        design = DesignRequirements(
            colors={"primary": "#1a73e8"},
            fonts={"body": "Inter, ~16px"},
        )
        result = format_design_block(design)
        assert "## Visual Design Requirements" not in result
        assert "### Colors" in result
        assert "`#1a73e8`" in result
        assert "### Typography" in result

    def test_returns_empty_for_empty_design(self):
        design = DesignRequirements()
        assert format_design_block(design) == ""

    def test_matches_format_design_section_content(self):
        design = DesignRequirements(
            colors={"primary": "#000", "bg": "#fff"},
            layout={"navigation": "top"},
            components=[{"name": "btn", "style": "rounded"}],
        )
        section = format_design_section(design)
        block = format_design_block(design)
        # Block should contain all section content except the heading.
        for line in block.splitlines():
            assert line in section

    def test_no_leading_blank_lines(self):
        design = DesignRequirements(colors={"primary": "#000"})
        result = format_design_block(design)
        assert not result.startswith("\n")

    def test_roundtrip_through_update_design_autogen(self):
        """update_design_autogen + spec parser recovers design fields."""
        from duplo.spec_reader import _parse_design_block
        from duplo.spec_writer import update_design_autogen

        design = DesignRequirements(
            colors={"primary": "#1a73e8", "bg": "#ffffff"},
            fonts={"body": "Inter, ~16px"},
            spacing={"gap": "16px"},
            layout={"navigation": "top"},
            components=[{"name": "card", "style": "rounded"}],
        )
        spec_text = "# My App\n\n## Purpose\n\nDo stuff.\n"
        block = format_design_block(design)
        modified = update_design_autogen(spec_text, block)
        # Parse just the ## Design body out of the modified text.
        # Find section between ## Design and next ## heading (or EOF).
        import re

        m = re.search(
            r"^## Design\n(.*?)(?=^## |\Z)",
            modified,
            re.MULTILINE | re.DOTALL,
        )
        assert m, "## Design section not found in modified spec"
        parsed = _parse_design_block(m.group(1))
        assert "### Colors" in parsed.auto_generated
        assert "`#1a73e8`" in parsed.auto_generated
        assert "### Typography" in parsed.auto_generated
        assert "Inter, ~16px" in parsed.auto_generated
        assert "### Spacing" in parsed.auto_generated
        assert "### Layout" in parsed.auto_generated
        assert "### Component Styles" in parsed.auto_generated
        assert "card" in parsed.auto_generated
