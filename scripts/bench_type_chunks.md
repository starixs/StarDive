# UTF-16 chunk sizes for Python `type` events

Measure the Unicode chunks emitted by `freefall/act/events.py` for a `type`
command, counting each chunk in UTF-16 units. Quartz's
`CGEventKeyboardSetUnicodeString` takes at most 20 UTF-16 units per event (and
the Swift planner already chunks at `typeChunk = 20` UTF-16 units), so a chunk
over 20 units is truncated or rejected when it reaches macOS. Run from a
checkout with the Freefall environment active:

```sh
python scripts/bench_type_chunks.py
```

The script calls the real `plan_events` on text only. It opens no window,
microphone or screen, uses no network, model or input device, and always exits
0. It prints a summary; `--json` includes the per-case chunk sizes in UTF-16
units.

- `chunks_over_20`: emitted chunks holding more than 20 UTF-16 units.
  Main emits 4 such chunks across the 7 cases (worst chunk 25 units:
  `a`*15 + 5 emoji, and 24 units for 12 CJK Extension B characters);
  with the fix every chunk is at most 20 units.
- `units_beyond_20`: UTF-16 units past the 20-unit limit in those chunks
  (the part Quartz drops). Main loses 14 units across the cases; the fix
  drops 0.
- `preserved`: cases whose concatenated chunks equal the input text. Both
  sides preserve the full text in the planner; the fix is what keeps Quartz
  from truncating it.
- `max_chunk_units`: main 25, branch 20.

| case | text | main chunk units | branch chunk units |
| --- | --- | --- | --- |
| ascii45 | `x` * 45 | 20, 20, 5 | 20, 20, 5 |
| ascii2000 | `x` * 2000 | 100 x 20 units | 100 x 20 units |
| emoji11 | 11 x U+1F600 | 22 | 20, 2 |
| emoji_mixed | `a`*15 + 5 emoji | 25 | 19, 6 |
| cjk_ext_b12 | 12 x U+20000 | 24 | 20, 4 |
| combining12 | 12 x `e` + U+0301 | 20, 4 | 20, 4 |
| meeting_notes | Chinese notes with 5 emoji | 23, 12 | 20, 15 |

The fix counts each character's UTF-16 units (`len(ch.encode("utf-16-le")) // 2`)
before adding it to the current chunk, flushing when the next character would
exceed 20 units, mirroring the Swift planner. ASCII text keeps the same
20-character chunks; non-BMP characters are never split because Python strings
are sequences of code points.
