# Unified native command-card presentation

The streaming adapter now presents native finite-choice commands (`/reasoning`
and supported `/fast` routes) and `/update` confirmations using the existing
plugin interaction design. Both the initial card and the inline callback result
use schema 2.0, the existing equal-width interaction-button component, normal-v2
body text and status tags consistent with approval cards. Choice buttons are
grouped into rows of at most two so a long reasoning-level list does not become
one narrow mobile row. Current-choice emphasis, native header colours and all
original text remain intact.

Three subclass builders delegate to the native builders before restyling:
`_picker_card`, `_build_update_prompt_card`, and
`_build_resolved_update_prompt_card`. Native callback dispatch, authorization,
chat ownership, picker state, choice application and update-response persistence
remain inherited. Button value dictionaries, including unknown future payload
fields, are preserved exactly. Pending/selected and yes/no answered states use
the same presentation layer. Scheduling failure retains the native pending
state; stale/duplicate clicks follow the original host rules.

Styling reads the owning adapter's profile. The existing startup-cached
`streaming.enabled` setting controls this presentation as it does streaming;
disabled adapters retain the exact built-in command-card JSON. No new user
setting is added. An unknown future native component structure retains the
complete original card and emits a content-free compatibility warning. Startup
checks cover the three builder call signatures and accept compatible static,
class or instance binding.

Existing Clarify v2, approval, ordinary command cards, streaming layout, compact
tool-result policy, footer reflow and native profile isolation are retained.
All changes live in the plugin; Hermes remains v0.23.1 at
`3b421578588243f920886e6fe79a6faa87ea026e`.

## Verification

Pure rendering tests cover ordered callbacks and future payload fields,
selection emphasis, long Chinese/emoji text, one/two/eleven choices, equal-width
two-column rows, answered states, yes/no semantic colours, immutable inputs and
unknown-component fallback.

Real-host probes exercise inherited callback routing, actual SDK serialization,
the exact selected value reaching the native applier, unauthorized/wrong-chat
and invalid clicks, failed scheduling, duplicate/expired clicks, yes/no update
resolution with mocked persistence, profile ownership, disabled presentation and
startup signature guards. The probes use disposable HOME directories and deny
network access. No real Feishu messages, update commands or model requests are
sent.

Final acceptance: **1588 regression tests**, **51 real-host platform checks**
and **18 review-receipt checks** passed. Ruff and mypy (51 source files) passed.
The regression suite retains the six baseline warnings, with no coroutine
lifecycle warnings or skipped cases. All three audit reports refer to identical
plugin source hashes and the pinned host commit. Network calls were zero and
host sources remained unchanged. Machine-readable reports and lint output are
in `unified-command-cards-20261118/`.
