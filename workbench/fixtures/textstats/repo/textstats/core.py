"""Word statistics for plain text. See TASK.md for the specification."""
from collections import Counter


def words(text):
    """Return the lowercased words of text, in order."""
    return text.lower().split(" ")


def word_count(text):
    """Number of words in text."""
    return len(words(text))


def top_words(text, n):
    """The n most frequent words as (word, count) pairs, most frequent first."""
    counts = Counter(words(text))
    return sorted(counts.items(), key=lambda kv: -kv[1])[:n]


def average_word_length(text):
    """Mean length of the words in text."""
    ws = words(text)
    return sum(len(w) for w in ws) / len(ws)
