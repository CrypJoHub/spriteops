import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import core


class ConnectorOrderTests(unittest.TestCase):
    def test_catalog_pins_box_then_github(self):
        original = core.gateway_list
        core.gateway_list = lambda: {
            "available": [
                {"provider": "slack", "display_name": "Slack"},
                {"provider": "github", "display_name": "GitHub"},
                {"provider": "box", "display_name": "Box"},
                {"provider": "airtable", "display_name": "Airtable"},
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
        self.assertEqual([c["provider"] for c in catalog["connectors"]],
                         ["box", "github", "airtable", "slack"])
        self.assertEqual([c["provider"] for c in catalog["connected"]],
                         ["box", "github", "airtable"])
        self.assertEqual(catalog["important_order"],
                         ["box", "github", "workos", "brain",
                          "voice", "fly", "sandbox"])

    def test_important_connector_menu_order(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "static", "index.html")) as f:
            html = f.read()
        start = html.index("const IMPORTANT_CONNECTORS=[")
        block = html[start:html.index("];", start)]
        positions = [block.index(f"id:'{name}'") for name in
                     ("box", "github", "workos", "brain",
                      "voice", "fly", "sandbox")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(
            "Box first, then GitHub, WorkOS, Brain, Voice, Fly and Sandbox",
            html)


if __name__ == "__main__":
    unittest.main()
