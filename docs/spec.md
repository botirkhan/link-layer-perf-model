# Microarchitecture spec: PCIe-style data link layer + performance counters

Version 1.0. This document specifies `rtl/pcie_dll.sv` (the DLL from
[pcie-link-layer-uvm](https://github.com/botirkhan/pcie-link-layer-uvm), unchanged) and the new
`rtl/dll_perf_csr.sv` counter block, and records the sizing decisions taken from the performance model in
`model/`. Requirement IDs in **bold** are traced to a check in [traceability.md](traceability.md).

## 1. Scope and goals

| Goal | Target |
|---|---|
| Sustained throughput | 1 TLP per cycle (1 beat = 1 TLP of 1–4 DW) when the link round trip is covered by buffers and credits |
| Reliability | every TLP delivered exactly once, in order, across TLP corruption and ACK/NAK loss |
| Observability | APB-readable event counters, enough to compute throughput, retry rate and stall rate in the field |
| Area | replay buffer depth and credit pool sized from the model (section 7), not guessed |

Out of scope: physical layer, framing, DLLP CRC-16, LTSSM/retraining, multiple credit classes (P/NP/Cpl),
periodic UpdateFC/ACK timers on idle links. The data-credit unit is 1 DW (PCIe uses 4 DW).

## 2. Block diagram

```mermaid
flowchart LR
  subgraph TX["pcie_dll transmit"]
    SRC["TL TX<br/>valid/ready"] --> GATE{"credit gate<br/>CL vs CC+need"}
    GATE --> SEQ["seq# (NTS) + LCRC"]
    SEQ --> RB["replay buffer<br/>RB_DEPTH entries"]
    SEQ --> OREG["output register"]
    RB -- replay --> OREG
    TMR["replay timer<br/>REPLAY_NUM"] --> RB
  end
  OREG -- "TLP beats" --> CH1["link, LAT cycles"]
  CH1 --> RXC
  subgraph RX["pcie_dll receive (link partner)"]
    RXC["LCRC + seq check<br/>(NRS)"] --> TLRX["TL RX"]
    RXC --> ACKG["ACK coalescing<br/>ACK_LATENCY / NAK_SCHEDULED"]
  end
  TLRX --> BUF["RX buffer<br/>CH / CD credits"]
  BUF --> FCS["UpdateFC sender"]
  ACKG -- "ACK/NAK" --> MUX(("DLLP mux"))
  FCS -- UpdateFC --> MUX
  MUX --> CH2["link, LAT cycles"]
  CH2 -- "ACK/NAK purge" --> RB
  CH2 -- "UpdateFC (CL)" --> GATE
  EV["status + handshake events"] --> CSR["dll_perf_csr<br/>APB3, 13 counters"]
```

## 3. Parameters

| Parameter | Default | Legal range | Meaning |
|---|---:|---|---|
| `RB_DEPTH` | 8 | power of 2, ≥ 2 | replay buffer entries (outstanding unacknowledged TLPs) |
| `REPLAY_TIMEOUT` | 128 | ≥ 1 | cycles without forward progress before a timer replay |
| `ACK_LATENCY` | 6 | 1–255 | ACK coalescing delay on the receive side |

## 4. Interfaces

### 4.1 `pcie_dll`

| Group | Signal | Dir | Width | Description |
|---|---|:-:|---:|---|
| clock/reset | `clk`, `rst_n` | in | 1 | single clock; asynchronous active-low reset |
| TL TX | `tl_tx_valid` / `tl_tx_ready` | in / out | 1 | valid/ready; transfer when both high on a rising edge |
| | `tl_tx_hdr` | in | 32 | `[1:0]` = LEN−1 (1–4 DW), rest opaque |
| | `tl_tx_data` | in | 128 | payload, DWs past LEN are 0 |
| Link TX | `lt_valid` / `lt_ready` | out / in | 1 | registered; beat held stable until `lt_ready` |
| | `lt_seq`, `lt_hdr`, `lt_data`, `lt_lcrc` | out | 12/32/128/32 | TLP beat with sequence number and LCRC |
| DLLP in | `di_valid`, `di_type` | in | 1, 2 | 0 ACK, 1 NAK, 2 UpdateFC; always accepted |
| | `di_seq`, `di_hdr_fc`, `di_data_fc` | in | 12/8/12 | AckNak_Seq_Num; cumulative credit limits |
| Link RX | `lr_valid`, `lr_seq`, `lr_hdr`, `lr_data`, `lr_lcrc` | in | | received TLP beat; always accepted |
| DLLP out | `do_valid`, `do_type`, `do_seq` | out | 1/2/12 | one-cycle ACK/NAK pulse |
| TL RX | `tl_rx_valid`, `tl_rx_hdr`, `tl_rx_data` | out | 1/32/128 | one-cycle pulse, no back-pressure |
| Status | `fc_init_done`, `stat_replay_start`, `stat_replay_timeout`, `stat_replay_rollover`, `stat_dllp_err`, `stat_rx_bad_lcrc` | out | 1 each | registered pulses (`fc_init_done` is a level) |

### 4.2 `dll_perf_csr`

| Signal | Dir | Width | Description |
|---|:-:|---:|---|
| `psel`, `penable`, `pwrite`, `paddr`, `pwdata` | in | 1/1/1/8/32 | AMBA APB3 slave, byte addresses |
| `prdata`, `pready`, `pslverr` | out | 32/1/1 | `pready` tied 1 (zero wait states), `pslverr` tied 0 |
| `inc` | in | 3 × NCNT | increment for counter *i* in `inc[3i+2:3i]`, sampled every cycle |

## 5. Functional requirements

Transmit:

- **TX-1** Each accepted TLP takes `NEXT_TRANSMIT_SEQ`, which then increments modulo 4096 (reset 0; `ACKD_SEQ` resets to 4095).
- **TX-2** Each accepted TLP is held in the replay buffer until acknowledged; a TLP is accepted only if the buffer is not full.
- **TX-3** An ACK/NAK whose sequence number is inside the window `(S − ACKD_SEQ) mod 4096 ≤ (NTS − 1 − ACKD_SEQ) mod 4096` purges every entry up to S; an out-of-window one is ignored and pulses `stat_dllp_err`.
- **TX-4** An in-window NAK that leaves entries in the buffer starts a replay the next cycle.
- **TX-5** A replay re-sends every remaining entry oldest first with its original sequence number; no new TLP is accepted while replaying; entries purged mid-replay are skipped; a NAK mid-replay restarts it.
- **TX-6** The replay timer runs while the buffer is non-empty and no replay is in progress, resets on forward progress, and starts a replay when it reaches `REPLAY_TIMEOUT`.
- **TX-7** `REPLAY_NUM` (2 bits) counts replays without forward progress; the wrap from 3 to 0 pulses `stat_replay_rollover`.
- **TX-8** A TLP needs 1 header and LEN data credits, charged on first transmission only; it may go out only if `(CL − (CC + need)) mod 2^N ≤ 2^(N−1)` for both credit types. The first UpdateFC (InitFC) sets `fc_init_done`.

Receive:

- **RX-1** A TLP with a bad LCRC is dropped and pulses `stat_rx_bad_lcrc`.
- **RX-2** A good TLP with `seq == NEXT_RCV_SEQ` is delivered on TL RX the next cycle, unchanged.
- **RX-3** A good TLP behind `NEXT_RCV_SEQ` is a duplicate: dropped, ACK scheduled.
- **RX-4** A bad LCRC or a sequence number ahead of `NEXT_RCV_SEQ` sends NAK(NRS−1) unless `NAK_SCHEDULED` is already set.
- **RX-5** ACKs are coalesced: ACK(NRS−1) goes out `ACK_LATENCY` cycles after the first TLP that needed one; NAK has priority.
- **RX-6** Receive credits are advertised as infinite by the DLL itself; finite receive buffering and UpdateFC are the job of the block behind TL RX (here the testbench's RX buffer, section 8).

Flow control at system level:

- **FC-1** The receiver never holds more than CH TLPs / CD DW: a credit returns to the transmitter only after the TLP leaves the receive buffer.

Counters / CSR (section 6):

- **CSR-1** `ID` reads 0x4C4C_0100 and `CFG` reads back the elaborated `RB_DEPTH`, `ACK_LATENCY`, `REPLAY_TIMEOUT`.
- **CSR-2** Counters advance only while `CTRL.COUNT_EN` = 1; writing `CTRL.CLEAR` = 1 zeroes all counters in the same cycle.
- **CSR-3** Each counter equals the exact number of events (or DW for `RX_DW`) in its counting window.
- **CSR-4** Zero-wait-state APB3 protocol; unmapped reads return 0; writes to read-only registers have no effect.

Clock and reset:

- **CR-1** One clock domain; every flop in both modules uses `posedge clk` with asynchronous active-low `rst_n`.
- **CR-2** After reset: no TLP is accepted before InitFC, the replay buffer is empty, `NTS = 0`, `ACKD_SEQ = 4095`, `NRS = 0`, all counters 0, `COUNT_EN = 0`.
- **CR-3** Reset release needs no ordering with the link partner: traffic starts by itself once InitFC arrives.

Performance (measured with the cycle model, section 7):

- **PERF-1** The Python model reproduces the RTL cycle for cycle: all 13 counters, `ID`/`CFG`, latency sum/max, RX-buffer peak, ordering and overflow checks match exactly on every regression configuration.
- **PERF-2** Error-free throughput equals `min(1, RB_DEPTH / (2·LAT + ACK_LATENCY + 4), CH / (2·LAT + 5), CD / (LEN·(2·LAT + 5)), 1/DRAIN)`.
- **PERF-3** Unloaded latency from TL TX accept to TL RX valid is `LAT + 2` cycles.
- **PERF-4** Sizing rule: for full link rate, `RB_DEPTH ≥ 2·LAT + ACK_LATENCY + 4` and `CH ≥ 2·LAT + 5`.
- **PERF-5** Under TLP corruption and ACK/NAK loss the link keeps delivering every TLP in order with no RX-buffer overflow.

## 6. CSR map (`dll_perf_csr`)

| Offset | Name | Access | Reset | Bits |
|---|---|:-:|---|---|
| 0x00 | `ID` | RO | 0x4C4C_0100 | "LL", version 1.0 |
| 0x04 | `CFG` | RO | param | `[31:24]` RB_DEPTH, `[23:16]` ACK_LATENCY, `[15:0]` REPLAY_TIMEOUT |
| 0x08 | `CTRL` | RW | 0 | `[0]` COUNT_EN, `[1]` CLEAR (write-1 pulse, reads 0) |
| 0x10 | `TX_NEW` | RO | 0 | new TLPs accepted from TL TX |
| 0x14 | `TX_BEATS` | RO | 0 | TLP beats on the link, first sends + retransmissions |
| 0x18 | `REPLAY_NAK` | RO | 0 | replays started by a NAK |
| 0x1C | `REPLAY_TMO` | RO | 0 | replays started by the replay timer |
| 0x20 | `ROLLOVER` | RO | 0 | REPLAY_NUM rollovers |
| 0x24 | `DLLP_ERR` | RO | 0 | out-of-window ACK/NAKs ignored |
| 0x28 | `RX_GOOD` | RO | 0 | TLPs delivered on TL RX |
| 0x2C | `RX_BAD_LCRC` | RO | 0 | received TLPs dropped for LCRC |
| 0x30 | `NAK_SENT` | RO | 0 | NAK DLLPs sent |
| 0x34 | `ACK_SENT` | RO | 0 | ACK DLLPs sent |
| 0x38 | `RX_DW` | RO | 0 | payload DW delivered |
| 0x3C | `TX_STALL` | RO | 0 | cycles TL TX was valid but not ready |
| 0x40 | `CYCLES` | RO | 0 | cycles with COUNT_EN = 1 |

Derived metrics: throughput = `RX_GOOD / CYCLES`; link efficiency = `TX_NEW / TX_BEATS`;
retry rate = `(TX_BEATS − TX_NEW) / TX_BEATS`; stall rate = `TX_STALL / CYCLES`. In this build the counter
block watches the transmit side of one DLL and the receive side of its partner (`tb/tb_link_perf.sv`); in a
single-port integration each port's own TX and RX events feed it.

## 7. Timing budget and sizing (from the model)

Round trips (cycles, derived in `model/analytic.py`, checked exactly in `tests/test_model.py` and against the RTL):

| Loop | Path | Cycles |
|---|---|---|
| ACK loop (replay-buffer slot) | TX output reg 1 + link LAT + RX reg 1 + ACK_LATENCY + DLLP reg 1 + link LAT + purge 1 | `2·LAT + ACK_LATENCY + 4` |
| Credit loop | TX output reg 1 + LAT + RX reg 1 + buffer pop 1 + FC reg 1 + LAT + CL update 1 | `2·LAT + 5` |
| One-way TLP latency | output reg 1 + LAT + RX reg 1 | `LAT + 2` |

Decisions (numbers from [sweep_results.md](sweep_results.md)):

1. **Replay buffer.** The default `RB_DEPTH = 8` reaches only 0.308 TLP/cycle on an 8-cycle link (bound 8/26).
   Full rate on that link needs 32 entries (16 gives 0.616). Rule: next power of two ≥ `2·LAT + ACK_LATENCY + 4`.
2. **ACK coalescing.** At LAT = 8 with 32 entries, ACK_LATENCY up to 8 keeps full rate while cutting ACK DLLPs
   from 0.50 to 0.11 per TLP; ACK_LATENCY = 16 drops throughput to 0.889. Choose ACK_LATENCY ≤ `RB_DEPTH − 2·LAT − 4`.
3. **Credits.** Header credits must cover `2·LAT + 5` TLPs: at LAT = 8, 24 header credits give ≥ 95% rate with 1-DW TLPs.
4. **Errors.** Go-back-N replay makes deep buffers pay more per error: at 2% TLP corruption a 32-entry buffer still
   delivers 0.703 TLP/cycle, but resends 26.9% of beats. Above ~5% corruption, throughput is error-bound, not buffer-bound.
5. **Replay timeout.** With heavy ACK/NAK loss a long timeout dominates: at 50% loss, REPLAY_TIMEOUT = 32 keeps 0.389
   TLP/cycle versus 0.088 at 512. The timeout must still exceed the ACK loop (here 26 cycles) to avoid spurious replays.

## 8. Error-recovery sequences

NAK recovery (TX-4, TX-5, RX-4):

```mermaid
sequenceDiagram
  participant T as TX (pcie_dll A)
  participant R as RX (pcie_dll B)
  T->>R: TLP seq 10 (LCRC corrupted on the link)
  T->>R: TLP seq 11, 12 (sent before the NAK arrives)
  Note over R: seq 10 fails LCRC -> NAK(9), NAK_SCHEDULED = 1
  Note over R: seq 11, 12 are ahead of NRS -> dropped, no second NAK
  R->>T: NAK(9) after LAT cycles
  Note over T: purge <= 9, start replay (stat_replay_start, timeout = 0)
  T->>R: replay seq 10, 11, 12 (original seq numbers, no credits charged)
  Note over R: seq 10 good -> deliver, NAK_SCHEDULED = 0, ACK pending
  R->>T: ACK(12) after ACK_LATENCY
  Note over T: purge <= 12, REPLAY_NUM = 0, timer = 0
```

Timer recovery (TX-6, TX-7): if the NAK above is lost, `NAK_SCHEDULED` blocks a second NAK, so nothing
acknowledges seq 10. The timer counts while the buffer is non-empty; at `REPLAY_TIMEOUT` the transmitter
replays from the oldest entry (`stat_replay_timeout = 1`) and increments `REPLAY_NUM`. Four timer replays in a row
without forward progress pulse `stat_replay_rollover` (where a real port would retrain).

Credit recovery (TX-8, FC-1): if the transmitter runs out of credits it stalls (`TX_STALL` counts the cycles) until an
UpdateFC raises the limit. UpdateFC is cumulative, so a lost one is repaired by the next. In this testbench
only ACK/NAKs are lost; UpdateFC losses are out of scope, since recovering from them needs a periodic UpdateFC timer.

## 9. Acceptance criteria

1. Every requirement above has a passing check in [traceability.md](traceability.md).
2. Model vs RTL cross-check: all regression configs and seeds match exactly (`docs/test_results.md`).
3. Every injected RTL bug changes at least one counter or check (`docs/mutation_results.md`).
4. The DLL keeps its existing UVM sign-off: 100% functional coverage, 0 scoreboard and assertion failures
   (pcie-link-layer-uvm `docs/test_results.md`).
