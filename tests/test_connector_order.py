import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import core


class ConnectorOrderTests(unittest.TestCase):
    def test_catalog_box_github_then_gateway_order_with_logos(self):
        original = core.gateway_list
        core.gateway_list = lambda: {
            "available": [
                {"provider": "slack", "display_name": "Slack",
                 "upstream_host": "slack.com"},
                {"provider": "github", "display_name": "GitHub",
                 "upstream_host": "api.github.com"},
                {"provider": "box", "display_name": "Box",
                 "website_url": "https://www.box.com",
                 "upstream_host": "api.box.com"},
                {"provider": "airtable", "display_name": "Airtable",
                 "upstream_host": "api.airtable.com"},
                {"provider": "custom_api", "display_name": "Custom API"},
            ],
            "connections": [
                {"provider": "github", "provider_account_name": "CrypJoHub"},
                {"provider": "box", "provider_account_name": "Box (CrypJo Hub)"},
                {"provider": "airtable", "provider_account_name": "Airtable"},
            ],
        }
        try:
            catalog = core.connectors_catalog()
        finally:
            core.gateway_list = original
        # Box, GitHub first; rest in gateway order, NOT alphabetical
        # (slack before airtable as the gateway listed them).
        self.assertEqual([c["provider"] for c in catalog["connectors"]],
                         ["box", "github", "slack", "airtable", "custom_api"])
        self.assertEqual(catalog["important_order"],
                         ["box", "github"])
        logos = {c["provider"]: c["logo_url"] for c in catalog["connectors"]}
        self.assertIn("domain=www.box.com", logos["box"])
        self.assertIn("domain=github.com", logos["github"])  # api. stripped
        self.assertIn("domain=slack.com", logos["slack"])
        self.assertIsNone(logos["custom_api"])  # UI monogram fallback

    def test_no_card_pinned_order_logos_no_dots(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "static", "index.html")) as f:
            html = f.read()
        self.assertNotIn("Important Connectors", html)
        self.assertNotIn("IMPORTANT_CONNECTORS", html)
        self.assertNotIn("important-conn", html)
        self.assertNotIn("conn-bullet", html)  # no green/grey dot
        self.assertIn("conn-logo", html)       # logo before name
        self.assertIn("conn-status", html)     # status as text
        # Mobile: six catalog rows visible, rest scrolls inside.
        self.assertIn("#connCatalog{max-height:calc(var(--conn-row)*6 + var(--conn-group)*2)}", html)
        start = html.index("const pinned=[")
        block = html[start:html.index("].filter(Boolean)", start)]
        positions = [block.index(x) for x in (
            "byProvider('box')", "byProvider('github')")]
        self.assertEqual(positions, sorted(positions))
        # Internal/auth surfaces get no catalog rows: catalog is
        # real connectable connectors only.
        for internal in ("brain", "voice", "workos", "fly", "sandbox"):
            self.assertNotIn(f"provider:'{internal}'", block)
        draw = html[html.index("async function loadConnectors"):]
        draw = draw[:draw.index("addEventListener('hashchange'")]
        self.assertNotIn("localeCompare", draw)  # rest not alphabetical
        # Clear Connected / Available demarcation divider labels.
        self.assertIn('conn-group">Connected · ${conn.length}</div>', draw)
        self.assertIn('conn-group">Available · ${avail.length}</div>', draw)
        # Integrations subsection: internal services live there, not in
        # the catalog, with logo tiles, status text and a Built-in tag
        # instead of a Connect button.
        self.assertIn('<h3 class="integ-head">Integrations</h3>', html)
        self.assertIn("can't be connected manually", html)
        integ = html[html.index("const integ=document.getElementById('integrations')"):]
        integ = integ[:integ.index("syncConnectorHeadStats()", integ.index("integ.innerHTML"))]
        for name in ("'Brain'", "'Voice'", "'WorkOS'", "'Fly'", "'Sandbox'"):
            self.assertIn(name, integ)
        self.assertIn("integ-tag", integ)
        self.assertIn("Built-in", integ)
        self.assertNotIn(">Connect<", integ)
        self.assertNotIn("conn-bullet", integ)
        # Always-visible catalog scrollbar (mobile hides native
        # overlay bars): custom track+thumb, synced and draggable,
        # so users can see the available list goes deeper.
        self.assertIn('class="conn-scrollbar" id="connScrollbar"', html)
        self.assertIn('class="conn-scroll-thumb" id="connScrollThumb"', html)
        self.assertIn(".conn-scrollbar{position:absolute", html)
        self.assertIn("const syncBar=()=>", draw)
        self.assertIn("box.onscroll=syncBar", draw)
        self.assertIn("thumb.onpointerdown", draw)


if __name__ == "__main__":
    unittest.main()
