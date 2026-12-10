# Issue #1208 Beacon Press product-page fixtures

Fetched on 2026-11-26 with a plain HTTP GET, saved unchanged.
Both are the publisher's public product pages, the evidence URLs of the two Beacon Press — Forthcoming rows named in the issue.

- `bombshell.html`: `https://www.beacon.org/Bombshell-P2620.aspx` (*Bombshell*, Saskia Alaïs).
- `beach-reading.html`: `https://www.beacon.org/Beach-Reading-P2632.aspx` (*Beach Reading*, Sari Edelstein).

Each page wraps its body in the ASP.NET form `id="aspnetForm"` and prints the blurb as bare text in `<div id="description"><span>…<br><br>…`, with no paragraph, JSON-LD or meta description.
