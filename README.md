# Link-Layer Performance Model & Microarchitecture Spec

[![ci](https://github.com/botirkhan/link-layer-perf-model/actions/workflows/ci.yml/badge.svg)](https://github.com/botirkhan/link-layer-perf-model/actions/workflows/ci.yml)

This repo has a **cycle-accurate Python performance model** of the PCIe-style data link layer from
[pcie-link-layer-uvm](https://github.com/botirkhan/pcie-link-layer-uvm). The model covers the replay buffer, ACK/NAK with ACK coalescing,
the replay timer, and credit-based flow control. It also has the **microarchitecture spec** that the sizing decisions come from.
The model is not just "close" to the RTL: for every configuration and seed it reproduces all 13 hardware performance counters
(read over APB from a new counter block) and the testbench's latency statistics **exactly**, on Vivado xsim locally and on Verilator in CI.

Start here: [spec](docs/spec.md) · [traceability](docs/traceability.md) · [sweep results](docs/sweep_results.md) ·
[model vs RTL results](docs/test_results.md) · [mutation results](docs/mutation_results.md)

## What it answers

How deep does the replay buffer need to be, how many credits does the receiver need, and what do ACK coalescing,
TLP corruption and ACK/NAK loss cost? The answers come from the model, checked against closed-form bounds
(`model/analytic.py`) and against the RTL:

| Loop | Cycles | Throughput bound (TLPs/cycle) |
|---|---|---|
| ACK round trip (frees a replay-buffer slot) | `2·LAT + ACK_LATENCY + 4` | `RB_DEPTH / (2·LAT + ACK_LATENCY + 4)` |
| Credit round trip | `2·LAT + 5` | `CH / (2·LAT + 5)`, `CD / (LEN·(2·LAT + 5))` |
| One-way TLP latency | `LAT + 2` | — |

## Results

### Model vs RTL (Vivado xsim 2026.1)

| | |
|---|---|
| Configurations × seeds matching **exactly** | **18 / 18** (10 configs covering buffer-, credit-, drain-, error- and timeout-limited regimes) |
| Values compared | 360: 13 APB counters + `ID`/`CFG` + 5 TB statistics (latency sum/max, RX-buffer peak, order errors, overflows) per run |
| Simulated | 396,000 cycles: 161,185 link beats, 134,971 TLPs delivered, 1,557 NAK replays, 1,100 timer replays, 29 REPLAY_NUM rollovers, 2,279 corrupted TLPs, 25,826 ACKs |
| RX-buffer overflows / out-of-order deliveries | 0 / 0 |
| CSR block, directed APB checks | 15 / 15 |
| Injected RTL bugs caught by the cross-check | **8 / 8** ([details](docs/mutation_results.md)) |
| Model speed | 189 sweep runs (3.78 M cycles) in 8 s on 3 cores; one xsim run of the same 22k cycles takes about 2.8 s |

`BUG_TIMER_NO_RESET` and `BUG_NAK_IGNORED` leave the link delivering every TLP in order; they only cost performance.
The cross-check still catches them, because counters like `TX_NEW` and `REPLAY_TMO` no longer match the model.

### Sizing results (cycle model, [all tables](docs/sweep_results.md))

| Question | Answer |
|---|---|
| Is the default 8-entry replay buffer enough? | Only on short links: 0.571 TLP/cycle at LAT=2, **0.308** at LAT=8 (exactly 8/26, the ACK-loop bound) |
| Replay buffer for ≥95% link rate | 16 entries at LAT=2, 32 at LAT=4–8, 64 at LAT=16; LAT=32 needs more than 64 |
| Model vs Little's-law bound (replay buffer) | within 1.8% at every point, exact below saturation |
| Header credits for ≥95% rate (1-DW TLPs) | 16 at LAT=4, 24 at LAT=8, 40 at LAT=16 (FC loop `2·LAT+5`) |
| ACK coalescing (LAT=8, RB=32) | ACK_LATENCY 1→8 cuts ACKs from 0.50 to 0.11 per TLP at full rate; 16 drops throughput to 0.889 |
| 2% TLP corruption (LAT=8) | RB=32 still delivers 0.703 TLP/cycle but resends 26.9% of beats; the go-back-N estimate gives 0.710 |
| 50% ACK/NAK loss (RB=16, LAT=8) | REPLAY_TIMEOUT=32 keeps 0.389 TLP/cycle; 512 collapses to 0.088 |

![throughput vs replay buffer depth](docs/plots/throughput_vs_rb_depth.png)
![goodput vs error rate](docs/plots/goodput_vs_error_rate.png)
![ACK coalescing](docs/plots/ack_coalescing.png)

More plots: [credits](docs/plots/throughput_vs_credits.png), [ACK/NAK loss vs timeout](docs/plots/ack_loss_vs_timeout.png).

## How the cross-check works

```
 source -> pcie_dll A (TX) -> forward channel: LAT cycles, LCRC corrupted at rate p -> pcie_dll B (RX) -> RX buffer (CH/CD credits) -> drain
              ^                                                                            |                     |
              +-------- reverse channel: LAT cycles, ACK/NAK lost at rate q <-- ACK/NAK ---+<---- UpdateFC -------+
                                     dll_perf_csr (APB3): 13 event counters
```

- `tb/tb_link_perf.sv` builds this system around two unchanged `pcie_dll` instances. It turns the counters on for a fixed window
  with APB writes, reads every register back over APB, and prints one result line. The TB itself is all synchronous logic,
  so xsim and Verilator agree.
- `model/linkmodel.py` simulates the same system. It mirrors every timing-relevant register of `pcie_dll.sv`, but carries
  "LCRC bad" as a flag instead of computing CRC-32. Errors come from the same 32-bit hash of the beat index on both sides,
  so the model and the RTL see identical error patterns.
- `scripts/run_regression.py` compares the 13 counters, `ID`/`CFG` (to prove the elaborated parameters), latency sum/max,
  RX-buffer peak, ordering errors and overflows. Any difference fails the run.
- The eight bugs injected into `pcie_dll.sv` (`BUG_*`) must each break the match. This proves the cross-check can see
  real RTL mistakes, including ones that leave the link working.

## Repo layout

| Path | What |
|---|---|
| `rtl/pcie_dll.sv` | the DLL under study (copied unchanged from pcie-link-layer-uvm) |
| `rtl/dll_perf_csr.sv` | APB3 performance-counter / config block (spec section 6) |
| `tb/tb_link_perf.sv` | two-DLL system testbench: delay-line channels, error injection, RX buffer, UpdateFC |
| `tb/tb_csr.sv` | directed APB checks of the counter block |
| `model/linkmodel.py` | cycle-accurate model (`python -m model.linkmodel --lat 8 --rb-depth 16 --ber 0.02`) |
| `model/analytic.py` | closed-form round trips and bounds |
| `scripts/sweep.py` | design-space sweeps → `docs/plots/`, `docs/sweep_results.md`, `reports/sweep.csv` |
| `scripts/run_regression.py` | model-vs-RTL cross-check + mutation testing (xsim or Verilator) |
| `tests/test_model.py` | closed-form timing, invariants on random configs, spec/traceability consistency |

## Running it

```
pip install pytest matplotlib
pytest -q tests                    # model self-checks
python scripts/sweep.py            # sweeps + plots
python scripts/run_regression.py   # needs Vivado xsim on PATH (or use run_sim.bat)
python scripts/run_regression.py --sim verilator --variant clean
```

## Limits

This is a simplified link with one lane and one TLP per beat. There is no physical layer, DLLP CRC, LTSSM, or P/NP/Cpl credit
classes, and the data-credit unit is 1 DW. Only ACK/NAKs are lost on the reverse channel; UpdateFC loss would need a periodic
UpdateFC timer, which the DLL does not have. Throughput is TLPs per cycle at one TLP per beat, so these numbers size buffers
in *TLPs*, not bytes.

## License

MIT
