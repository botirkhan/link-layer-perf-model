# Requirement traceability

Every requirement in [spec.md](spec.md) maps to at least one check that fails when the requirement is broken.
`tests/test_model.py::test_spec_requirements_are_traced` keeps this table and the spec in step, and
`test_regression_configs_named_in_trace_exist` checks that every `xcheck:` config named here exists.

Check sources:

- **UVM**: the UVM + SVA environment in [pcie-link-layer-uvm](https://github.com/botirkhan/pcie-link-layer-uvm) (same `pcie_dll.sv`). It has scoreboard checks `S*`, SVA properties, and covergroup bins `cg_*.cp_*`. That repo's sign-off is 12/12 seeds, 100% coverage, and 8/8 mutants caught.
- **xcheck**: the model-vs-RTL cross-check in this repo (`scripts/run_regression.py`). `xcheck:<config>` is a configuration whose 13 counters and 5 TB statistics must match the model exactly.
- **mutant**: an injected RTL bug that the cross-check catches (`docs/mutation_results.md`).
- **pytest**: `tests/test_model.py`.
- **csr-tb**: directed APB checks in `tb/tb_csr.sv`.

| Req | Summary | UVM test / coverage bin | This repo |
|---|---|---|---|
| TX-1 | seq numbers, mod-4096 | S2, SVA `B4_new_seq`; `cg_tlp.cp_wrap` | `xcheck:rb_sized` (20k TLPs, wraps 4096) |
| TX-2 | replay buffer, full stall | S3, SVA `B1_occupancy`; `cg_replay.cp_out` bins one..full | `xcheck:rb_limited`, mutant `BUG_PURGE_OFF_BY_ONE`; pytest `test_replay_buffer_bound_is_exact_below_saturation` |
| TX-3 | ACK/NAK window + purge | S3, S9; `cg_dllp.cp_window` in/out_of_window, `cg_dllp.cp_acked` | `xcheck:ber_dllp_loss` (`DLLP_ERR` counter = 0 in-window) |
| TX-4 | NAK starts replay | S5, SVA `R1_nak_replays`; `cg_replay.cp_cause` bin nak | `xcheck:ber_2pct` (`REPLAY_NAK`), mutant `BUG_NAK_IGNORED` |
| TX-5 | replay order / skip / restart | S4, SVA `R2_replay_oldest`, `B3_no_new_in_replay`; `cg_dllp.cp_replay` bin replaying | `xcheck:ber_dllp_loss`, mutant `BUG_REPLAY_SKIP` |
| TX-6 | replay timer | S6, SVA `T1_timer_reset`, `T2_timeout_only_when_expired`, `T3_timer_bound`; `cg_replay.cp_cause` bin timer | `xcheck:ack_blackout` (`REPLAY_TMO`), mutant `BUG_TIMER_NO_RESET` |
| TX-7 | REPLAY_NUM rollover | S7; `cg_replay.cp_rollover` bin rolled | `xcheck:ack_blackout` (`ROLLOVER`) |
| TX-8 | credit gate, InitFC | S8, SVA `B2_credits`; `cg_tlp.cp_starve` bins hdr_credits / data_credits | `xcheck:hdr_credits`, `xcheck:data_credits`, mutant `BUG_CREDIT_OFF_BY_ONE`; pytest `test_header_credit_bound_is_exact` |
| RX-1 | bad LCRC dropped + flagged | S11, SVA `X2_bad_lcrc_flag`; `cg_rx.cp_err` bin corrupt | `xcheck:ber_2pct` (`RX_BAD_LCRC`), mutants `BUG_RX_LCRC_IGNORED`, `BUG_LCRC_NO_SEQ` |
| RX-2 | in-order delivery | S10, S11, SVA `X1_rx_delivered`; `cg_rx.cp_err` bin good | all xcheck configs (TB `order_err` = 0, `RX_GOOD`) |
| RX-3 | duplicate dropped, ACK scheduled | S14, SVA `X1_rx_only_good`; `cg_rx.cp_err` bin dup | `xcheck:ber_dllp_loss` (timer replays re-send delivered TLPs), mutant `BUG_RX_DUP_DELIVER` |
| RX-4 | NAK on error, NAK_SCHEDULED | S13, SVA `D1_acknak_seq`; `cg_rx.cp_prev` × `cg_rx.cp_err`, `cg_rx_resp.cp_type` bin nak | `xcheck:ber_2pct` (`NAK_SENT`) |
| RX-5 | ACK coalescing | S12, SVA `D1_acknak_seq`, `D2_dllp_type`; `cg_rx_resp.cp_type` bin ack | `xcheck:short_ack`, `xcheck:long_link` (`ACK_SENT`); sweep 4 (`docs/sweep_results.md`) |
| RX-6 | DLL advertises infinite credits | partner overflow check (receiver side has no back-pressure) | TB RX buffer + UpdateFC sender (`tb/tb_link_perf.sv`) |
| FC-1 | RX buffer never overflows | partner overflow check | all xcheck configs (TB `rx_overflow` = 0), `xcheck:slow_drain`; pytest `test_invariants_random` |
| CSR-1 | ID / CFG read-back | — | csr-tb ops 0–1; every xcheck run compares `ID` and `CFG` to the elaborated parameters |
| CSR-2 | COUNT_EN window, CLEAR | — | csr-tb ops 4–11, 18–21; xcheck counts exactly cycles [WARM, WARM+CYC) (`CYCLES` counter) |
| CSR-3 | exact event counts | — | all xcheck configs (13 counters vs model) |
| CSR-4 | APB3 zero-wait, RO / unmapped | — | csr-tb ops 12–17 (`pready`=1, `pslverr`=0 on every access) |
| CR-1 | single clock, async reset | SVA `N1_no_x` | xsim + Verilator give identical counters (CI) |
| CR-2 | reset state, no TLP before InitFC | S8 (no TLP before `fc_init_done`) | csr-tb ops 2–3 (CTRL and counters reset to 0); every xcheck run includes the post-reset InitFC wait, and the RTL's accept times (latency sum) match the model |
| CR-3 | no reset ordering needed | — | every xcheck run starts traffic from InitFC alone |
| PERF-1 | model == RTL cycle for cycle | — | all xcheck configs × seeds (`docs/test_results.md`) |
| PERF-2 | throughput bound formula | — | pytest `test_replay_buffer_bound_is_exact_below_saturation`, `test_header_credit_bound_is_exact`, `test_drain_bound`; `xcheck:rb_limited` (8/18) |
| PERF-3 | unloaded latency LAT+2 | — | pytest `test_isolated_tlp_latency`; `xcheck:short_ack` (latency 18 = 16+2) |
| PERF-4 | sizing rule for full rate | — | `xcheck:rb_sized` (RB=32 ≥ 26 gives 1.0 TLP/cycle); sweeps 1–2 |
| PERF-5 | recovery under errors | blackout / nak_storm scenarios | `xcheck:ber_dllp_loss`, `xcheck:ack_blackout`, `xcheck:long_link`; pytest `test_invariants_random` |
