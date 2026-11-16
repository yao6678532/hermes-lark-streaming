# Compact tool-result presentation repair

The native Hermes migration delivers complete tool results to the existing
tracker. Previously, compact mode shortened input detail but still rendered
successful result blocks. A small answer that loaded a 55,742-character skill
document therefore became six physical Feishu cards.

Compact mode now omits successful result bodies in the shared tool-panel
projection and the direct card builder. It retains tool names, status, elapsed
time and the existing sanitized compact input detail. Raw tracker output and
result blocks remain intact, allowing full mode to retain its existing result
presentation. Error diagnostics remain visible.

When a terminal event arrives without a matching start, the tracker marks its
fallback detail as result-derived. Compact mode suppresses that detail too;
otherwise the same result could reappear as a different field. This provenance
is internal and adds no user configuration. Normal compact result omission is
not reported as budget degradation; genuine title-only/window degradation still
is. Hiding input detail does not undo the compact result policy, and the
existing full-mode behavior with hidden input detail remains unchanged.

The fix covers live updates, terminal rebuilds, rollover seals and direct
builder calls. It changes no platform registration, host source, configuration
defaults, card styling, raw model/tool data, 27,000-byte protection or the prior
footer reflow repair.

## Validation

The actual incident was replayed offline through native events, the existing
controller, document projector and mocked CardKit SDK. The same skill result
now produces one approximately 4.2KB final card (4,218 bytes in this replay),
with the original reasoning, tool step, final answer and Run Details footer.
No real model requests, quota requests or Feishu messages were sent.

Added regressions cover repeated large native tool results remaining one card
in compact mode, full-mode rollover retaining the original results, orphan
terminal-event detail, error diagnostics, input-detail visibility and exact
element estimation. Historical tests that required compact mode to show
successful result bodies now assert the explicitly approved compact policy.

Final acceptance: **1578 regressions, 41 native host checks, 18 receipt checks**
passed with no skipped cases. Ruff and mypy passed. The six regression warnings
match the existing baseline; no new coroutine lifecycle warnings were recorded.
All native reports share identical plugin hashes, confirm unchanged host source
and record zero network calls. Evidence is in
[`compact-tool-results-20261116/`](compact-tool-results-20261116/).
