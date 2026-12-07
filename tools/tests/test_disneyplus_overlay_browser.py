"""Exercise the production Disney+ injection in local Chrome; no site or profile."""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

from providers import DISNEYPLUS_OVERLAY_STYLE_ID, get_provider  # noqa: E402


SETUP_JS = """() => {
    const host = document.createElement('main-app-controls-overlay');
    host.style.cssText = 'display:block;width:320px;height:80px';
    document.body.appendChild(host);
    const root = host.attachShadow({mode: 'open'});
    const footer = document.createElement('div');
    footer.className = 'controls-footer';
    footer.style.cssText = 'display:block;width:320px;height:30px';
    root.appendChild(footer);
    footer.attachShadow({mode: 'open'}).innerHTML =
        '<div role="slider" aria-valuenow="0" style="display:block;height:20px">Progress</div>';
    const bug = document.createElement('title-bug');
    bug.style.cssText = 'display:block;width:200px;height:40px';
    root.appendChild(bug);
    bug.attachShadow({mode: 'open'}).innerHTML =
        '<div data-qa="title-bug.area">'
        + '<button data-qa="title-bug.arrow title-bug.backArrow" '
        + 'style="background-color:rgb(239,239,239);width:40px;height:40px"></button>'
        + '<div data-qa="title-bug.container"><span data-qa="title-bug.subtitle" '
        + 'style="color:rgb(255,255,255)">T1:E4 Episodio 4</span></div></div>';
    const pip = document.createElement('button');
    pip.setAttribute('data-qa', 'toggle-mini-player.button-container');
    pip.textContent = 'PiP';
    root.appendChild(pip);
    const veil = document.createElement('style');
    veil.textContent = 'main-app-controls-overlay::before,'
        + 'main-app-controls-overlay::after{content:"";position:fixed;inset:0;'
        + 'background-image:linear-gradient(rgba(0,0,0,.7),transparent)}';
    document.head.appendChild(veil);
}"""

SNAPSHOT_JS = """(styleId) => {
    const host = document.querySelector('main-app-controls-overlay');
    const root = host.shadowRoot;
    const footer = root.querySelector('.controls-footer');
    const bug = root.querySelector('title-bug');
    const title = bug.shadowRoot.querySelector('span');
    const back = bug.shadowRoot.querySelector('[data-qa~="title-bug.backArrow"]');
    const pip = root.querySelector('[data-qa="toggle-mini-player.button-container"]');
    const caption = document.querySelector('aside');
    const count = (holder) => holder.querySelectorAll(`style[id^="${styleId}-"]`).length;
    return {
        footerOpacity: getComputedStyle(footer).opacity,
        pipOpacity: getComputedStyle(pip).opacity,
        titleHostOpacity: getComputedStyle(bug).opacity,
        titleText: title.textContent,
        backBackground: getComputedStyle(back).backgroundColor,
        maskBefore: getComputedStyle(host, '::before').opacity,
        maskAfter: getComputedStyle(host, '::after').opacity,
        captionOpacity: getComputedStyle(caption).opacity,
        captionColor: getComputedStyle(caption).color,
        styleCounts: {
            head: count(document.head),
            overlay: count(root),
            title: count(bug.shadowRoot),
        },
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
            page.set_content('<aside style="color:white">Caption</aside>')
            page.evaluate(SETUP_JS)
            baseline = page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID)
            assert baseline["styleCounts"] == {"head": 0, "overlay": 0, "title": 0}
            assert baseline["maskBefore"] == "1"
            assert baseline["titleHostOpacity"] == "1"

            hidden = {
                **baseline,
                "footerOpacity": "0",
                "pipOpacity": "0",
                "titleHostOpacity": "0",
                "maskBefore": "0",
                "maskAfter": "0",
                "styleCounts": {"head": 1, "overlay": 1, "title": 0},
            }
            for _ in range(2):
                result = toggle(page, True)
                assert result["ok"], result
                assert [rule["matched"] for rule in result["rules"]] == [1, 1, 1, 1]
                assert page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID) == hidden

            for expected_removals in (2, 0):
                result = toggle(page, False)
                assert result["ok"] and not result["active"], result
                assert len(result["removed"]) == expected_removals
                assert page.evaluate(SNAPSHOT_JS, DISNEYPLUS_OVERLAY_STYLE_ID) == baseline
        finally:
            browser.close()
