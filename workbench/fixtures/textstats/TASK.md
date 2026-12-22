# Task: fix textstats

`textstats/core.py` has bugs. Make it follow this specification (stdlib only, keep the public API):

- A **word** is a maximal run of letters, digits or apostrophes (`'`). Everything else (spaces, tabs,
  newlines, punctuation) separates words. Words are compared lowercased. `words(text)` returns them in order.
- `word_count(text)` is the number of words. Empty or whitespace/punctuation-only text has 0 words.
- `top_words(text, n)` returns the `n` most frequent words as `(word, count)` pairs, highest count first;
  **ties are ordered alphabetically**. Fewer than `n` distinct words returns all of them; `n <= 0` returns `[]`.
- `average_word_length(text)` is the mean length of the words; **0.0 when there are no words**.

Only change files under `textstats/`. Tests live in `tests/` and must not be modified.
