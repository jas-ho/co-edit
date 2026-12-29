---
title: exclusions compose fixture
note: <!-- TODO(robin): in frontmatter, fires -->
---

# Heading One

Intro prose with a real marker. <!-- TODO(robin): first real marker -->

```
fenced block containing a marker-looking line
<!-- TODO(robin): inside fence, fires -->
and an inline backtick span `<!-- TODO(robin): inline span inside fence -->` inside the fence
```

Inline code span containing a marker: `<!-- TODO(robin): inline code span -->` stays hidden.

[ref]: https://example.com "A link reference definition"

**Anchor:** <!-- TODO(robin): anchor quoted, must not fire -->

More prose with a second real marker. <!-- QUESTION(robin): second real marker? -->

---

This is a thematic break, not frontmatter — the count=1 frontmatter rule
must not treat this second `---` line as another frontmatter fence.

A third real marker lives here. <!-- NOTE(robin): third real marker -->
