# Upstream reconciliation - 2026-11-06

Reviewed upstream: Cheerwhy/hermes-lark-streaming main
76835fdad0743364dd69bae437e72fe047a7a7ff (v0.14.0).

This is a maintained rewrite, not an unchanged copy of upstream. The merge keeps
the fork implementation deliberately (ours tree strategy); ancestry alone does
not mean the native adapter was ported. Runtime changes are the separately
tested completion-wrapper and background-layout fixes, now published in main.

| Upstream area | Decision |
|---|---|
| v0.13 split-gateway anchors | Superseded by the declarative table and current/legacy tests |
| status environment source #103 | Existing scoped secret loader and managed launcher retained |
| v0.14 native platform/stream integration | Reviewed; adapter migration deferred, not enabled; current owner remains reversible hooks |
| v0.14 packaging/CI | Keep fork package, exact-host compatibility CI and tests |
| PR115 repeated config parse | Already implemented with TTL, nanosecond stat, lock and last-good retention |
| issue82 approvals/review | Existing dedicated hook paths retained |
| bilingual release notes | Retained in upstream history; fork changelog follows its own 1.x version |

Upstream controller/rendering contracts differ. A raw merge would remove
Footer/account/history features and create two competing delivery owners.
Native migration needs separate adapter-parity work; this release does not claim
that migration. No duplicate delivery owner or old 0.x patcher is installed.


The inherited CI matrix still named September 0.21.x tags which do not contain
run_turn_progress.py. CI exposed the mismatch before deployment; the declared
minimum is now 0.22.5 and the matrix tests two real accepted hosts plus main.
No failure is relabeled as a success and old unsupported hosts are not claimed.
