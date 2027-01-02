import os, tempfile, unittest
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp())
from spriteops import core, sandboxes

class SpendTests(unittest.TestCase):
    def test_fmt_subcent(self):
        self.assertEqual(core.fmt_usd(0.0001), "$0.0001")
        self.assertEqual(core.fmt_usd(0), "$0.0000")
        self.assertEqual(core.fmt_usd(None), "unavailable")
        self.assertEqual(core.fmt_usd(0.49), "$0.49")
    def test_anonymous_unavailable_not_zero(self):
        sp = core.spend_summary({"role":"anonymous"})
        self.assertIsNone(sp["sandbox_usd"]); self.assertIsNone(sp["model_usd"])
        self.assertIsNone(sp["fly_month_usd"])
    def test_owner_sandbox_total(self):
        actor={"role":"owner","scope":"owner"}
        self.assertIsInstance(sandboxes.spend_total(actor), float)
        sp=core.spend_summary(actor)
        self.assertIsNotNone(sp["sandbox_usd"]); self.assertIsNotNone(sp["model_usd"])
    def test_member_scoped(self):
        actor={"role":"member","scope":"ws:other-test","workspace_id":"other-test","workspace_role":"member"}
        self.assertEqual(sandboxes.spend_total(actor), 0.0)
        self.assertIsNone(core.spend_summary(actor)["model_usd"])
    def test_ask_cost_source_labelled(self):
        a=core.ask("what is your spend?", actor_role="owner")["answer"]
        self.assertIn("Sandbox metered spend", a); self.assertIn("unavailable", a)
        self.assertNotIn("Fly usage this month: $0.00", a)
if __name__=="__main__": unittest.main()

class DataTruthTests(unittest.TestCase):
    def test_anonymous_state_public_only(self):
        st=core.state({"role":"anonymous"})
        self.assertEqual(st["watchlist"],[])  # anonymous: no owner watchlist (per-user isolation)
        self.assertEqual(st["runs"],[]); self.assertEqual(st["artifacts"],[])
        self.assertIsNone(st["totals"]["disk_bytes"])
        self.assertTrue(all(h["repo"].lower()=="crypjohub/spriteops" for h in st["hackathons"]))
    def test_member_state_workspace_only(self):
        st=core.state({"role":"member","workspace_id":"ws-nonexistent-test","scope":"ws-nonexistent-test"})
        self.assertEqual(st["watchlist"],[]); self.assertEqual(st["hackathons"],[])
        self.assertEqual(st["flow"]["dispatches"],[])
    def test_no_hardcoded_spent_or_catalog(self):
        from pathlib import Path
        html=(Path(__file__).parent.parent/"static/index.html").read_text()
        self.assertNotIn("['Spent','$0.00']",html)
        self.assertNotIn("136 connectors",html)
        self.assertNotIn(":'136'",html)
