import pathlib, unittest
HTML=(pathlib.Path(__file__).resolve().parents[1]/"static/index.html").read_text()
class HistoryScroll(unittest.TestCase):
    def test_scroll_container(self):
        self.assertIn(".run-history-scroll{max-height:440px;overflow-y:auto",HTML)
        self.assertIn("@media(max-width:700px){.run-history-scroll{max-height:420px}}",HTML)
        self.assertIn("scrollbar-color:rgba(60,68,82,.38) transparent",HTML)
        self.assertIn("const _scroll=el('div','run-history-scroll','')",HTML)
        self.assertNotIn("_shown<6",HTML)
if __name__=="__main__": unittest.main()
