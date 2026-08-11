# Fail points covered by the test suite

This document maps critical equity-loss fail points to tests under `tests/`.
These regressions protect against losing a filled bag, missing exits, or false accounting.

| # | Fail point | Expected behavior | Tests |
|---|------------|-------------------|-------|
| 1 | Balance RPC error / Helius 429 | Must **not** empty-close; keep position; retry | `test_empty_close.py::test_rpc_429_does_not_empty_close`, `test_rpc_error_then_balance_recovers_stays_open`, `test_zero_interrupted_by_rpc_error_resets_streak`, `test_sell_all_rpc_fail_on_size_does_not_empty_close`, `test_monitor_resilience.py::test_balance_error_during_tp_does_not_close`, `test_token_balance.py` |
| 2 | True zero after confirmed sell | Empty-close only after **N consecutive successful** zero reads | `test_true_zero_closes_only_after_n_successful_reads`, `test_transient_zero_then_real_balance_resets_streak` |
| 3 | Wrong tx attribution on buy retry | Failed retry must not claim prior fill leftovers | `test_buy_attribution.py::test_failed_retry_does_not_claim_prior_fill`, `test_retry_refreshes_baseline_so_leftover_not_delta`, `test_recover_landed_buy_requires_ok_sig`, `test_recover_landed_buy_ok_sig` |
| 4 | Position closed while tokens remain | Never mark closed if wallet still holds bag | `test_never_close_while_tokens_remain_via_sell_all`, `test_post_sell_balance_rpc_fail_keeps_open` |
| 5 | Mark price failure (None / exception / 429) | No empty-close; stay open; exits wait/retry | `test_mark_failure_keeps_position_open`, `test_mark_exception_in_tick_keeps_open` |
| 6 | Sell fails (tx / slippage / timeout) | Stay open; backoff/retry; never closed on failed sell | `test_failed_sell_keeps_position_open_and_retries` |
| 7 | Optimistic buy confirm before tx succeeded | No fill claim without signature OK | `test_fill_requires_signature_ok_not_just_delta`, `test_balance_read_error_during_await_does_not_fake_fill`, `test_fill_when_sig_ok_and_delta` |
| 8 | Concurrent / max concurrent with existing position | `has_token` / `open_count` gate duplicates | `test_concurrency.py` |
| 9 | Giveback / TP / SL after transient mark failures | Exits still evaluate when marks recover | `test_tp_evaluates_after_mark_recovers`, `test_giveback_after_transient_failures` |
| 10 | `sol_out=0` accounting race | Do not empty-close if tokens remain | `test_sol_out_zero_with_tokens_remaining_not_empty_close`, `test_never_close_while_tokens_remain_via_sell_all` |
| 11 | Helius / Jupiter intermittent monitor failures | Loop continues; position stays open | `test_monitor_loop_survives_tick_exception`, `test_rpc_error_then_balance_recovers_stays_open` |
| 12 | `assume_zero_token_balance_on_pump_buy` edge cases | Assume-zero only on first attempt; retries refresh baseline | `test_assume_zero_only_first_attempt_baseline`, `test_retry_refreshes_baseline_so_leftover_not_delta` |

## Config knobs

- `monitor.empty_balance_confirm_reads` (default **3**): consecutive successful zero-balance RPC reads required before `position_closed_empty`.

## How to run

```bash
.\.venv\Scripts\python.exe -m pytest tests -q
```

## Related production fixes

- `src/solana_client.py`: `token_balance` raises `BalanceReadError` on RPC failure (never returns fake 0).
- `src/positions.py`: `_maybe_close_if_empty` + streak; probes distinguish read failure vs empty.
- `src/trader.py`: buy fill tied to signature status + per-attempt baseline; sell pre-balance errors do not mean empty.
