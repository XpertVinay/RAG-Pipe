"""Integration tests verifying minimal ChatGPT-inspired UI layout and multi-theme integrity."""

from pathlib import Path
import pytest
from httpx import AsyncClient

from app.config import get_settings

settings = get_settings()


@pytest.mark.asyncio
async def test_minimal_ui_layout_on_root_page(client: AsyncClient, monkeypatch):
    """Verify rendered dashboard omits room-context-banner, room/project sidebar tabs, default welcome bloat, and hides evidence inspector initially."""
    for optimized in (False, True):
        monkeypatch.setattr(settings, "USE_OPTIMIZED_ASSETS", optimized)
        res = await client.get("/")
        assert res.status_code == 200
        html = res.text

        # 1. No room-context-banner or room sidebar tab or separate project sidebar tab
        assert 'id="room-context-banner"' not in html
        assert 'id="tab-btn-rooms"' not in html
        assert 'id="tab-btn-projects"' not in html

        # 2. History renamed to Chats and combined with Projects in #panel-history
        assert 'id="tab-btn-history"' in html
        assert '>Chats<' in html
        assert 'id="projects-list"' in html
        assert 'id="history-list"' in html

        # 3. No default bloated welcome-screen content inside #messages-container
        assert "Industry Briefing" not in html
        assert "Priority Architecture Directives" not in html
        assert 'id="messages-container"' in html

        # 4. Source Evidence Inspector hidden initially
        assert 'id="evidence-panel"' in html
        assert "workstation-right-collapsed" in html

        # 5. All 5 themes remain intact
        for choice in ("system", "dark", "cyber", "sunset", "light"):
            assert f'data-theme-choice="{choice}"' in html


def test_evidence_collapse_rule_precedence_in_workstation_css():
    """Verify .workstation-right-collapsed appears after min-width: 1200px rule in workstation.css."""
    css_path = Path(__file__).resolve().parent.parent / "app" / "static" / "css" / "workstation.css"
    css = css_path.read_text(encoding="utf-8")
    desktop_idx = css.rfind("@media screen and (min-width: 1200px)")
    collapsed_idx = css.rfind("#evidence-panel.workstation-right-collapsed")
    assert desktop_idx != -1 and collapsed_idx > desktop_idx
