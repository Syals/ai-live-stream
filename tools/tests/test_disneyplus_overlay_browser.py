"""Exercise the production Disney+ injection in local Chrome; no site or profile."""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

from providers import DISNEYPLUS_OVERLAY_STYLE_ID, get_provider  # noqa: E402


SETUP_JS = """() => {
    const controls = document.querySelector('main').attachShadow({mode: 'open'});
    controls.innerHTML = `
        <div class="controls-footer" style="width: 320px; height: 30px"></div>
        <section></section>
        <button data-qa="toggle-mini-player.button-container">PiP</button>`;
    controls.querySelector('.controls-footer').attachShadow({mode: 'open'}).innerHTML =
        '<div role="slider" aria-valuenow="0" style="height: 20px">Progress</div>';
    controls.querySelector('section').attachShadow({mode: 'open'}).innerHTML =
        '<div data-qa="title-bug.container"><span data-qa="title-bug.subtitle" '
        + 'style="color: rgb(255, 255, 255)">T1:E4 Episodio 4</span></div>';
}"""

SNAPSHOT_JS = """(styleId) => {
    const controls = document.querySelector('main').shadowRoot;
    const footer = controls.querySelector('.controls-footer');
    const slider = footer.shadowRoot.querySelector('[role=slider]');
    const titleRoot = controls.querySelector('section').shadowRoot;
    const title = titleRoot.querySelector('span');
    const pip = controls.querySelector('button');
    const caption = document.querySelector('aside');
    const rect = slider.getBoundingClientRect();
    const x = rect.x + rect.width / 2;
    const y = rect.y + rect.height / 2;
    return {
        footerOpacity: getComputedStyle(footer).opacity,
        pipOpacity: getComputedStyle(pip).opacity,
        titleColor: getComputedStyle(title).color,
        titleOpacity: getComputedStyle(title).opacity,
        captionOpacity: getComputedStyle(caption).opacity,
        captionColor: getComputedStyle(caption).color,
        titleText: title.textContent,
        sliderPosition: slider.getAttribute('aria-valuenow'),
        sliderRect: [rect.x, rect.y, rect.width, rect.height],
        hitSlider: footer.shadowRoot.elementFromPoint(x, y) === slider,
        styles: [controls, titleRoot].map(root =>
            root.querySelectorAll(`style[id^="${styleId}-"]`).length),
    };
}"""


def test_disneyplus_overlay_rules_apply_and_are_reversible():
    toggle = get_provider("disneyplus").set_overlay_hidden
    assert toggle is not None
    with sync_playwright() as playwright:
        # Non-persistent, headless context: never opens Disney+ or the recording profile.
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page()
            page.set_content('<main></main><aside style="color:white">Caption</aside>')
            page.evaluate(SETUP_JS)
            baseline = page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID)
            assert baseline["hitSlider"] is True
            assert baseline["styles"] == [0, 0]

            for _ in range(2):
                result = toggle(page, True)
                assert result["ok"], result
                assert [rule["matched"] for rule in result["rules"]] == [1, 1, 1]
                assert page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID) == {
                    **baseline,
                    "footerOpacity": "0",
                    "pipOpacity": "0",
                    "titleColor": "rgba(0, 0, 0, 0)",
                    "styles": [1, 1],
                }

            for expected_removals in (2, 0):
                result = toggle(page, False)
                assert result["ok"] and not result["active"], result
                assert len(result["removed"]) == expected_removals
                assert page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID) == baseline
        finally:
            browser.close()
