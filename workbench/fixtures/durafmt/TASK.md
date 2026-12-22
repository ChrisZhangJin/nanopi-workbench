# Task: fix durafmt

`durafmt/core.py` has bugs. Make it follow this specification (stdlib only, keep the public API):

- Durations are whole seconds (`int`). The units are `d` (86400 s), `h` (3600 s), `m` (60 s) and `s` (1 s).
- `humanize(seconds)` formats a duration as space-separated parts,
  **largest unit first, skipping units that are zero** (for example days, hours, minutes and seconds each shown
  only when non-zero). **0 seconds is `"0s"`.** A negative duration raises `ValueError`.
- `parse_duration(text)` is the inverse: it reads one or more `<digits><unit>` parts and returns the total number
  of seconds. Units are **case-insensitive**, parts may be written with or without whitespace between them
  (surrounding whitespace is ignored) and in any order. **Anything else raises `ValueError`**: empty or
  blank text, a part without a unit or digits, an unknown unit, or any other stray characters.
- `short_clock(seconds)` formats a duration as a clock: `MM:SS` when under one hour, otherwise `H:MM:SS`.
  Minutes and seconds are zero padded to two digits, hours are not padded and **are not wrapped at 24**.
  A negative duration raises `ValueError`.

Only change files under `durafmt/`. Tests live in `tests/` and must not be modified.
