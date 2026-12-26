"""What people can read and reach: text colors on their backgrounds, and the layout rules for a narrow page. The
rules are checked as text; how a page looks still needs a browser."""

from __future__ import annotations

import re

import pytest

from gaia.ui import control, layout, questions, screens, settings_page, shell, theme

CSS = theme.CSS + theme.review_css()
READABLE = 4.5  # WCAG AA for text of a normal size


def light(color: str) -> float:
    parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    high, low = sorted((light(a), light(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_contrast_is_measured_as_the_standard_says() -> None:
    assert contrast("#000000", "#FFFFFF") == pytest.approx(21)
    assert contrast("#777777", "#FFFFFF") == pytest.approx(4.48, abs=0.01)


@pytest.mark.parametrize("back", ["#FFFFFF", theme.CANVAS, theme.TABLE_HEAD, theme.SELECTED])
@pytest.mark.parametrize("name", ["INK", "BODY", "MUTED", "PRIMARY"])
def test_text_is_readable_on_every_background(name: str, back: str) -> None:
    assert contrast(getattr(theme, name), back) >= READABLE


@pytest.mark.parametrize("kind", theme.CODE_COLORS)
def test_code_is_readable(kind: str) -> None:
    assert contrast(theme.CODE_COLORS[kind], theme.CANVAS) >= READABLE
    assert f".token.{kind} {{ color: {theme.CODE_COLORS[kind]}" in CSS


def rules(query: str) -> str:
    """Everything the stylesheet says under this @container or @media query."""
    out = []
    for m in re.finditer(re.escape(query) + r"[^{]*\{", CSS):
        at, deep = m.end(), 1
        while deep:
            deep += {"{": 1, "}": -1}.get(CSS[at], 0)
            at += 1
        out.append(CSS[m.end() : at - 1])
    assert out, query
    return " ".join(" ".join(out).split())


def test_every_brace_in_the_stylesheet_is_closed() -> None:
    assert CSS.count("{") == CSS.count("}")


@pytest.mark.parametrize(
    ("query", "rule"),
    [
        ("@container page (max-width: 620px)", ".rowk, .rowl { grid-template-columns: minmax(0, 1fr)"),
        ("@container page (max-width: 620px)", ".rowc { grid-template-columns: 1fr"),
        ("@container page (max-width: 700px)", ".failrow { grid-template-columns: minmax(0, 1fr)"),
        ("@container page (max-width: 520px)", ".row3 { grid-template-columns: 1fr"),
        ("@container page (max-width: 620px)", '[class*="st-key-qacts_"] { flex-wrap: wrap !important'),
        ("@container page (max-width: 900px)", '[class*="st-key-schrow_person_"]'),
        ("@media (hover: none), (max-width: 768px)", '"stSidebarCollapseButton"] { visibility: visible'),
    ],
)
def test_a_narrow_page_has_its_own_layout(query: str, rule: str) -> None:
    assert rule in rules(query)


def test_a_form_or_message_out_of_sight_is_brought_into_view(monkeypatch: pytest.MonkeyPatch) -> None:
    drawn: list[str] = []
    monkeypatch.setattr(layout.st, "html", lambda x, **_: drawn.append(x))
    layout.bring_into_view("panel_set_area")
    layout.bring_into_view("okstrip_queue", phone_only=True)
    assert '".st-key-panel_set_area"' in drawn[0] and "if (true ||" in drawn[0]
    assert '".st-key-okstrip_queue"' in drawn[1] and "if (false ||" in drawn[1]
    assert settings_page.bring_into_view is questions.bring_into_view is layout.bring_into_view


def test_a_popover_opened_from_the_keyboard_takes_the_focus_and_gives_it_back() -> None:
    assert "s[0].focus()" in shell.POPOVER_KEYS and "back.focus()" in shell.POPOVER_KEYS


def test_checks_read_as_words_and_approving_them_says_what_happens() -> None:
    assert control.check_words is screens.check_words
    assert (
        "Testing the checks" in screens.BUSY["approve_checks"] and "minute" in screens.BUSY["approve_checks"]
    )


def test_the_unseen_button_over_a_step_stays_unseen_while_gaia_works() -> None:
    shown = theme.busy_css()
    at = shown.index("opacity: 0.72")
    assert "wizgo_" in shown[at:] and shown[at:].count("opacity: 0; }") == 1


def test_a_list_of_tables_keeps_its_height_when_it_loses_the_focus() -> None:
    """It shrank between pressing and releasing the button below it, so the first click on that button did nothing."""
    assert (
        '.stMultiSelect [data-testid="stMultiSelectTagsContainer"] input { min-width: 48px !important; }'
        in CSS
    )
