# Footer-aware card packing

The previous byte projector packed the body first, then appended the terminal
footer. When that last append overflowed, it allocated a new card containing
only the footer, even when redistributing body content could avoid that card.

The overflow branch now packs backwards from the complete footer. It tries
whole body elements and tool steps first, then measures a fitting suffix of an
oversized text element. Paragraph/line boundaries take priority over arbitrary
cuts; fenced code is closed and reopened across physical cards. Nested panel
wrappers, display settings, text order and the complete original content remain
intact. Fragments sharing an element ID stay on different physical cards.

The footer remains atomic and appears only on the last physical card. Its
actual JSON size participates in the reflow, including late background-review
updates. An indivisible image or interactive component that genuinely cannot
fit beside the footer can still require a footer-only card; an oversized footer
fails explicitly rather than dropping any content. Size checks also allow for
the one-byte growth from JSON `true` to `false` when streaming is closed.

Small cards and the existing non-overflow projection path are unchanged. This
patch retains the 27,000-byte budget, existing streaming reserve, serializers,
renderer, footer contents and user configuration. It implements the footer
packing requirement; the broader serialization/reservation tuning remains a
separate change.

## Verification

Regression cases cover a three-card result becoming two, active and sealed
cards, Chinese/emoji, reasoning and tool panel styling, fenced code, late
background footer growth through the SDK boundary, and atomic-image fallback.
An independent deterministic comparison of 440 text-card inputs against the
previous projector retained all content, reduced card count in 80 inputs,
increased it in none, and produced no footer-only cards for those splittable
text inputs. These samples are not a guarantee of optimal packing for every
possible card structure.

The native acceptance commands use Hermes v0.23.1 at
`3b421578588243f920886e6fe79a6faa87ea026e`, a disposable HOME, cached historical
cleanup fixtures and a denied network boundary. No live model requests or
Feishu messages are used. Runtime deployment is separate from this development
patch.

Final local acceptance: **1571 regressions, 41 host contracts, 18 receipt checks**
passed, with no skipped cases. Ruff and mypy passed. The six regression warnings
match the existing baseline; no new coroutine lifecycle warnings were recorded.
All three native reports use the same plugin source hashes, record zero network
calls, and confirm unchanged Hermes source. Evidence is in
[`footer-packing-20261115/`](footer-packing-20261115/).
