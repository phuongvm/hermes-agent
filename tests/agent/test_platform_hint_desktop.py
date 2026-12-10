"""Fork contract for inline diagrams on the desktop chat surface."""

from agent.prompt_builder import PLATFORM_HINTS


def test_desktop_hint_advertises_inline_mermaid_and_compact_svg_without_raw_thresholds():
    hint = PLATFORM_HINTS["desktop"]
    assert (
        "Fenced ```mermaid and compact ```svg blocks render inline as diagrams in the chat; "
        "use ```mermaid proactively for architecture, flows, and sequences."
    ) in hint
    diagram_hint = hint.split("Deliver files by writing", 1)[0]
    for forbidden in ("2000", "2,000", "SVG_MIN_CHARS", "160", "1200"):
        assert forbidden not in diagram_hint, f"Desktop hint must not duplicate raw threshold token {forbidden!r}"
