"""Chat thread is expanded-only; compact card keeps latest answer."""
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text()


def test_full_thread_hidden_by_default():
    assert "body:not(.chat-max) .chat-thread{display:none!important}" in HTML
    assert "body:not(.chat-max) .chat-thread.has-chat{display:flex" not in HTML
    # Expanded chat still renders the full thread.
    assert "body.chat-max .chat-thread{flex:1;overflow:auto" in HTML


def test_compact_card_preserves_latest_answer():
    assert "Compact card: preserve only the latest answer" in HTML
    assert "const last=[...chatData].reverse().find(m=>m.role!=='user')" in HTML
    assert "va.textContent=last.text" in HTML
    # Pending Ask remains visible compactly too.
    assert "va.textContent='Checking live state…'" in HTML


if __name__ == "__main__":
    test_full_thread_hidden_by_default()
    test_compact_card_preserves_latest_answer()
    print("chat compact-default tests ok")
