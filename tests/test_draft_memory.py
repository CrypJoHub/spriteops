import os, tempfile, time, unittest
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp())
from spriteops import core, memory

class DraftMemory(unittest.TestCase):
    def ask(self, q, role="anonymous", scope=None, history=None):
        t = time.time()
        r = core.ask(q, None, history or [], actor_role=role,
                     identity={"scope": scope})
        self.assertLess(time.time() - t, 5, q)
        return r

    def test_submission_draft_completes_anonymous(self):
        r = self.ask("Make a draft for the SpriteOps submission")
        self.assertEqual(r["action"], "submission_draft")
        self.assertIn("Title: SpriteOps", r["answer"])
        self.assertIn("not posted, not submitted", r["answer"])
        self.assertEqual(r["phase"]["name"], "done")

    def test_draft_never_leaks_mislinked_hackathon_row(self):
        # Regression: saved Fly row once carried CrypJoHub/aegis-stream
        # with the SpriteOps demo; the draft must still link spriteops.
        st = {"hackathons": [{"repo": "CrypJoHub/aegis-stream",
                              "name": "Fly.io Hack-mas",
                              "deadline": "2027-01-02T09:00",
                              "demo_url": "https://spriteops-cal6v.sprites.app",
                              "checklist": []}]}
        for shorter in (False, True):
            text = core._submission_draft(st, shorter=shorter)
            self.assertIn("github.com/CrypJoHub/spriteops", text)
            self.assertNotIn("aegis-stream", text)
            self.assertIn("https://spriteops-cal6v.sprites.app", text)
        # Exact SpriteOps row wins over a newer other-project row.
        st["hackathons"].insert(0, {"repo": "CrypJoHub/veilprime",
                                    "name": "BNB Privacy",
                                    "demo_url": "https://veilprime.vercel.app",
                                    "checklist": []})
        st["hackathons"].append({"repo": "CrypJoHub/spriteops",
                                 "name": "Fly.io Hack-mas",
                                 "deadline": "2027-01-02T09:00",
                                 "demo_url": "https://spriteops-cal6v.sprites.app",
                                 "checklist": []})
        text = core._submission_draft(st)
        self.assertIn("github.com/CrypJoHub/spriteops", text)
        self.assertNotIn("veilprime", text)
        self.assertEqual(
            core._primary_hackathon(st["hackathons"])["repo"],
            "CrypJoHub/spriteops")

    def test_shorter_followup_and_whats_left(self):
        d = self.ask("make a draft for our submission")
        hist = [{"role": "user", "text": "make a draft"},
                {"role": "assistant", "text": d["answer"]}]
        r = self.ask("make it shorter", history=hist)
        self.assertLess(len(r["answer"]), len(d["answer"]))
        r = self.ask("what's left before submission?")
        self.assertIn("Still to do before submission", r["answer"])

    def test_learning_isolation_correction_forget(self):
        a, b = "ws_test_a", "ws_test_b"
        memory.forget(a, "all"); memory.forget(b, "all")
        self.ask("remember I prefer short drafts", "member", a)
        r = self.ask("make a draft for the SpriteOps submission", "member", a)
        self.assertNotIn("Demo script", r["answer"])  # short style applied
        r2 = self.ask("make a draft for the SpriteOps submission", "member", b)
        self.assertIn("Demo script", r2["answer"])  # isolated
        self.ask("from now on give more detail in drafts", "member", a)
        r3 = self.ask("make a draft for the SpriteOps submission", "member", a)
        self.assertIn("Demo script", r3["answer"])  # correction wins
        self.ask("forget all", "member", a)
        self.assertEqual(memory.recall(a), [])
        r4 = self.ask("what do you remember?", "member", a)
        self.assertIn("nothing yet", r4["answer"])

    def test_anonymous_no_persistence_and_no_secrets(self):
        r = self.ask("remember I prefer short drafts")
        self.assertEqual(memory.recall(None), [])
        self.assertIsNone(memory.remember("ws_x", "k", "my password is hunter2"))
        self.assertEqual(memory.recall("ws_x"), [])

    def test_ambiguous_and_compound(self):
        r = self.ask("do it")
        self.assertIn("what", r["answer"].lower())
        r = self.ask("make a draft for the SpriteOps submission then make it shorter",
                     "member", "ws_compound")
        self.assertIn("Step 2", r["answer"])

    def test_stale_working_phase_recovers(self):
        core.set_phase("searching", "Thinking")
        core._phase["ts"] = time.time() - 1000
        self.assertEqual(core.phase()["name"], "error")

if __name__ == "__main__":
    unittest.main()
