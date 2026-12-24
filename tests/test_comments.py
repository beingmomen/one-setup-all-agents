"""Which comments of a file an edit loses (`_core/comments.py`)."""

import unittest

import _bootstrap  # noqa: F401  (adds src/ to sys.path)
from one_setup_all_agents._core.comments import lost_comments
from one_setup_all_agents._core.toml_edit import BEGIN, END


class LostCommentTests(unittest.TestCase):
    def test_jsonc(self):
        text = '{ // one\n "a": "// text \\" /* text */", /* two\n lines */ "b": 1 // one\r\n}'
        self.assertEqual(lost_comments(text, text), ())
        self.assertEqual(lost_comments(text, "{}"), ("// one", "// one", "/* two\n lines */"))
        self.assertEqual(lost_comments(text, "{} // one"), ("// one", "/* two\n lines */"))
        self.assertEqual(lost_comments("{}", text), ())

    def test_toml(self):
        text = (
            "# one\r\n"
            'a = "# text \\" # text" # two\n'
            "b = 'C:\\' # three\n"
            'c = """\n# text " \\""" # text""""" # four\n'
            "d = '''\n# text '' # text'''' # five\n"
            "e = [ # six\n 1 ]\n"
            "f = \"\" # it's\n"
            "g = '' # seven\n"
        )
        lost = ("# one", "# two", "# three", "# four", "# five", "# six", "# it's", "# seven")
        self.assertEqual(lost_comments(text, "", is_toml=True), lost)
        self.assertEqual(lost_comments(text, text, is_toml=True), ())

    def test_the_marks_of_the_managed_region(self):
        text = f"# one\n{BEGIN}\n# two\n{END}\n"
        self.assertEqual(lost_comments(text, "", is_toml=True), ("# one", "# two"))


if __name__ == "__main__":
    unittest.main()
