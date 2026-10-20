"""Brand profile: built from the real sources, with brand.md as the checked-in fallback."""
from __future__ import annotations

from pathlib import Path

import pytest

from reels_kg.wmv import brand, config

from .content_helpers import cdb  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_cache():
    brand.clear_cache()
    yield
    brand.clear_cache()


def _sources_present() -> bool:
    return (Path(config.HYPERFRAMES_ROOT) / "videos/WMV_ALL_SCRIPTS.md").exists() and \
        (Path(config.SKILLS_ROOT) / "wmv-hooks/SKILL.md").exists()


@pytest.mark.skipif(not _sources_present(), reason="WMV sources not on this machine")
def test_build_from_real_sources_has_every_part():
    md = brand.build_from_sources()
    for part in ("## Brand rules every script follows", "Only Instagram is named", "## Vox script rules",
                 "never use the word \"exhibit\"".lower(), "## North star", "They sell tickets. We find vibes.",
                 "## Hooks Arpit picks and rejects", "Rejected (don't reuse", "| Guess-and-reveal |",
                 "## Guardrails (wmv-hooks skill)", "{{city_venues_scanned}}", "Tonight is allowed."):
        assert part.lower() in md.lower(), part


@pytest.mark.skipif(not _sources_present(), reason="WMV sources not on this machine")
def test_checked_in_brand_md_is_up_to_date():
    assert brand.build_from_sources() == config.BRAND_MD.read_text(encoding="utf-8")


def test_falls_back_to_brand_md_without_sources(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "HYPERFRAMES_ROOT", tmp_path / "nope")
    monkeypatch.setattr(config, "SKILLS_ROOT", tmp_path / "nope")
    assert brand.brand_markdown(refresh=True) == config.BRAND_MD.read_text(encoding="utf-8")
    assert "city_venues_scanned" in brand.tokens()


def test_last_resort_without_brand_md(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "HYPERFRAMES_ROOT", tmp_path)
    monkeypatch.setattr(config, "SKILLS_ROOT", tmp_path)
    monkeypatch.setattr(config, "BRAND_MD", tmp_path / "missing.md")
    md = brand.brand_markdown(refresh=True)
    assert "wheresmyvibe.com" in md and brand.tokens() == list(brand.DEFAULT_TOKENS)


def test_write_brand_md_refuses_without_sources(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "HYPERFRAMES_ROOT", tmp_path)
    with pytest.raises(FileNotFoundError):
        brand.write_brand_md(tmp_path / "out.md")


@pytest.mark.skipif(not _sources_present(), reason="WMV sources not on this machine")
def test_write_brand_md_to_a_temp_path(tmp_path):
    out = brand.write_brand_md(tmp_path / "brand.md")
    assert out.read_text().startswith("# WMV brand profile")


def test_md_section_stops_at_same_level_heading():
    text = "# A\n## One\nbody 1\n### deeper\nkept\n## Two\nbody 2\n---\n"
    assert brand.md_section(text, "^One") == "body 1\n### deeper\nkept"
    assert brand.md_section(text, "^Two") == "body 2" and brand.md_section(text, "Missing") == ""


def test_tokens_from_vo_scripts_excludes_doc_token():
    assert brand.tokens_from_vo_scripts('{"t": "{{city}} {{tokens}} {{a_b}}"}') == ["a_b", "city", "weekend_dates"]
    assert brand.tokens_from_vo_scripts(None) == list(brand.DEFAULT_TOKENS)


def test_node_block(cdb):
    nid = cdb.upsert_node("persona", "Priya", body="Can't decide", meta={"emotion": "relief", "hooks": ["a", "b"]})
    block = brand.node_block(cdb, nid, "Persona")
    assert block.startswith("## Persona: Priya") and "emotion: relief" in block and '["a", "b"]' in block
    assert brand.node_block(cdb, None, "X") == "" and brand.node_block(cdb, 999, "X") == ""
