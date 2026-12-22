import unittest

from textstats import top_words, word_count, words


class PublicWordTests(unittest.TestCase):
    def test_multiple_spaces(self):
        self.assertEqual(word_count("the  quick   brown fox"), 4)

    def test_punctuation_is_not_part_of_words(self):
        self.assertEqual(words("Hello, world! Hello."), ["hello", "world", "hello"])

    def test_top_words_counts(self):
        self.assertEqual(top_words("b a b c b a", 2), [("b", 3), ("a", 2)])


if __name__ == "__main__":
    unittest.main()
