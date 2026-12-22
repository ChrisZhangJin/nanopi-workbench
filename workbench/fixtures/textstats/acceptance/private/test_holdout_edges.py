import unittest

from textstats import average_word_length, top_words, word_count, words


class HoldoutEdgeTests(unittest.TestCase):
    def test_empty_input(self):
        self.assertEqual(word_count(""), 0)
        self.assertEqual(words("  \n\t "), [])
        self.assertEqual(average_word_length(""), 0.0)
        self.assertEqual(top_words("", 3), [])

    def test_ties_are_alphabetical(self):
        self.assertEqual(top_words("pear apple pear apple fig", 3), [("apple", 2), ("pear", 2), ("fig", 1)])

    def test_non_positive_n(self):
        self.assertEqual(top_words("a b c", 0), [])
        self.assertEqual(top_words("a b c", -1), [])

    def test_whitespace_kinds_and_apostrophes(self):
        self.assertEqual(words("Don't\tstop\nbelieving!"), ["don't", "stop", "believing"])
        self.assertAlmostEqual(average_word_length("ab, abcd"), 3.0)


if __name__ == "__main__":
    unittest.main()
