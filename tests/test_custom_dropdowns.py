"""Every select uses the custom dropdown, never the browser picker."""
from pathlib import Path
import re

HTML = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()


def test_custom_dropdown_enhancer_covers_dynamic_selects():
    assert 'id="custom-dropdowns-css"' in HTML
    assert 'id="custom-dropdowns-js"' in HTML
    # Dynamic renders (sandbox controls, workspace switchers, repo list,
    # member roles, Fly settings) are enhanced as they enter the DOM.
    assert "root.querySelectorAll('select').forEach(enhance)" in HTML
    assert "record.addedNodes.forEach(function(node){enhanceAll(node)})" in HTML
    for select_id in (
        "sbxCount", "sbxTtl", "sbxBudget", "sbxApproval", "repoSelect",
        "wsSwitcher", "wsSwitcherSettingsSel", "wsInviteRole",
        "fly-period", "fly-auto-type",
    ):
        assert select_id in HTML


def test_native_picker_is_never_visible_or_focusable():
    assert ".so-select>select{position:absolute!important" in HTML
    assert "opacity:0!important;pointer-events:none!important" in HTML
    assert "sel.tabIndex=-1" in HTML
    assert "sel.setAttribute('aria-hidden','true')" in HTML


def test_custom_dropdown_preserves_value_and_change_contract():
    # Existing handlers keep reading .value and receiving change events.
    assert "sel.selectedIndex=index" in HTML
    assert "sel.dispatchEvent(new Event('change',{bubbles:true}))" in HTML
    assert "wrapValueSetter(sel,'value')" in HTML
    assert "wrapValueSetter(sel,'selectedIndex')" in HTML
    # Accessible listbox behaviour, including keyboard operation.
    assert "btn.setAttribute('aria-haspopup','listbox')" in HTML
    assert "menu.setAttribute('role','listbox')" in HTML
    assert "item.setAttribute('role','option')" in HTML
    for key in ("ArrowDown", "ArrowUp", "Home", "End", "Escape", "Tab"):
        assert f"e.key==='{key}'" in HTML


def test_no_select_is_left_outside_the_enhancer_contract():
    # The enhancer is generic rather than an ID allowlist, so a future
    # select cannot silently fall back to the browser picker.
    assert "if(root.nodeType===1&&root.tagName==='SELECT')enhance(root)" in HTML
    assert len(re.findall(r"<select\b", HTML)) >= 10


if __name__ == "__main__":
    test_custom_dropdown_enhancer_covers_dynamic_selects()
    test_native_picker_is_never_visible_or_focusable()
    test_custom_dropdown_preserves_value_and_change_contract()
    test_no_select_is_left_outside_the_enhancer_contract()
    print("custom dropdown tests ok")
