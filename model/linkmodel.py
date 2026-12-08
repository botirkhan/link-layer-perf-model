"""Cycle-accurate performance model of the PCIe-style link in rtl/pcie_dll.sv.

The model is two DLL halves connected back to back, the same system the RTL
testbench (tb/tb_link_perf.sv) builds:

    source --> [A: DLL transmit] --fwd channel (L cycles, TLP errors)--> [B: DLL receive] --> RX buffer --> drain
                     ^                                                          |                 |
                     +------------- rev channel (L cycles, ACK/NAK loss) <------+-- ACK/NAK -------+-- UpdateFC

Every register of pcie_dll.sv that affects timing is modelled, using the same
update order, so for the same configuration and seed the model reproduces the
RTL's event counters cycle for cycle. LCRC is not computed: a corrupted TLP is
carried as a crc_ok=False flag, which is what the RTL receiver ends up deciding.

Run one configuration:   python -m model.linkmodel --lat 8 --rb 16
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field

M12 = 0xFFF
M32 = 0xFFFFFFFF
ACK, NAK, UPDFC = 0, 1, 2
RING = 64          # channel delay-line slots (latency must be < RING)

COUNTERS = ("tx_new", "tx_beats", "replay_nak", "replay_tmo", "rollover", "dllp_err",
            "rx_good", "rx_bad_lcrc", "nak_sent", "ack_sent", "rx_dw", "tx_stall", "cycles")


def mix32(x: int) -> int:
    """32-bit integer hash; tb/tb_link_perf.sv has the same function."""
    x = (x * 0x9E3779B1) & M32
    x ^= x >> 16
    x = (x * 0x85EBCA6B) & M32
    x ^= x >> 13
    x = (x * 0xC2B2AE35) & M32
    x ^= x >> 16
    return x


def prob_to_thr(p: float) -> int:
    """Error probability -> 20-bit threshold used by both model and TB."""
    return max(0, min(1 << 20, round(p * (1 << 20))))


@dataclass
class Config:
    rb_depth: int = 8            # RB_DEPTH (power of 2, >= 2)
    replay_timeout: int = 128    # REPLAY_TIMEOUT
    ack_latency: int = 6         # ACK_LATENCY
    lat: int = 4                 # one-way channel latency, cycles (1..63)
    cred_h: int = 127            # receiver buffer: header credits (<= 127)
    cred_d: int = 2047           # receiver buffer: data credits in DW (<= 2047)
    drain: int = 1               # receiver consumes one TLP every `drain` cycles
    tlp_len: int = 4             # payload DW per TLP (1..4); 0 = cycle 1,2,3,4
    ber_thr: int = 0             # P(TLP corrupted) * 2^20
    dber_thr: int = 0            # P(ACK/NAK DLLP lost) * 2^20
    seed: int = 1
    warmup: int = 2000           # counters enabled for cycles [warmup, warmup+cycles)
    cycles: int = 20000

    def check(self) -> None:
        assert self.rb_depth >= 2 and self.rb_depth & (self.rb_depth - 1) == 0, "RB_DEPTH must be 2^k"
        assert 1 <= self.lat < RING
        assert 1 <= self.cred_h <= 127 and 4 <= self.cred_d <= 2047
        assert self.drain >= 1 and 0 <= self.tlp_len <= 4
        assert 1 <= self.ack_latency <= 255 and self.replay_timeout >= 1
        assert self.warmup >= 4


class DllTx:
    """Transmit half of pcie_dll (A side)."""

    def __init__(self, c: Config):
        self.N = c.rb_depth
        self.PM = (2 * c.rb_depth) - 1          # PW+1-bit pointer mask
        self.IM = c.rb_depth - 1
        self.RT = c.replay_timeout
        self.rb_seq = [0] * c.rb_depth
        self.rb_hdr = [0] * c.rb_depth
        self.rd = self.wr = self.rp = 0
        self.nts, self.ackd = 0, M12
        self.replaying = False
        self.timer = 0
        self.replay_num = 0
        self.cl_h = self.cc_h = self.cl_d = self.cc_d = 0
        self.fc_init = False
        self.lt_valid, self.lt_seq, self.lt_hdr = False, 0, 0
        self.st_start = self.st_tmo = self.st_roll = self.st_derr = False

    def step(self, tx_valid, hdr, di_v, di_type, di_seq, di_h, di_d, lt_ready=True):
        """Evaluate one clock. Returns (tx_ready, tx_accept); state moves to the next cycle."""
        PM = self.PM
        replaying_cur = self.replaying
        count = (self.wr - self.rd) & PM
        rb_full = count == self.N
        out_free = (not self.lt_valid) or lt_ready
        tx_len = (hdr & 3) + 1
        h_room = (self.cl_h - self.cc_h - 1) & 0xFF
        d_room = (self.cl_d - self.cc_d - tx_len) & M12
        credit_ok = self.fc_init and h_room <= 128 and d_room <= 2048

        is_acknak = di_v and di_type in (ACK, NAK)
        is_nak = di_v and di_type == NAK
        dist_s = (di_seq - self.ackd) & M12
        outstanding = (self.nts - 1 - self.ackd) & M12
        seq_ok = is_acknak and dist_s <= outstanding
        progress = seq_ok and dist_s != 0
        purge_n = (dist_s & PM) if progress else 0
        rd_n = (self.rd + purge_n) & PM
        remain = (self.wr - rd_n) & PM
        nak_replay = seq_ok and is_nak and remain != 0
        timer_expire = (not self.replaying) and count != 0 and self.timer == self.RT and not progress
        replay_start = nak_replay or timer_expire
        rp_off = (self.rp - rd_n) & PM
        rp_eff = rd_n if rp_off > remain else self.rp

        tx_ready = out_free and (not self.replaying) and (not rb_full) and credit_ok
        tx_accept = tx_valid and tx_ready
        replay_load = self.replaying and (not replay_start) and out_free and rp_eff != self.wr

        # ---- next state (all right-hand sides use current values)
        wr = self.wr
        if self.lt_valid and lt_ready:
            self.lt_valid = False
        if tx_accept:
            self.lt_valid, self.lt_seq, self.lt_hdr = True, self.nts, hdr
            self.rb_seq[wr & self.IM] = self.nts
            self.rb_hdr[wr & self.IM] = hdr
            self.wr = (wr + 1) & PM
            self.nts = (self.nts + 1) & M12
            self.cc_h = (self.cc_h + 1) & 0xFF
            self.cc_d = (self.cc_d + tx_len) & M12
        elif replay_load:
            i = rp_eff & self.IM
            self.lt_valid, self.lt_seq, self.lt_hdr = True, self.rb_seq[i], self.rb_hdr[i]
        if seq_ok:
            self.rd = rd_n
            self.ackd = di_seq
        if replay_start:
            self.replaying = True
            self.rp = rd_n
        elif self.replaying:
            self.rp = ((rp_eff + 1) & PM) if replay_load else rp_eff
            if rp_eff == wr:
                self.replaying = False

        self.st_start = replay_start
        self.st_tmo = replay_start and not nak_replay
        self.st_derr = is_acknak and not seq_ok
        self.st_roll = False
        if count == 0 or replay_start or replaying_cur or progress:
            self.timer = 0
        elif self.timer != self.RT:
            self.timer += 1
        rn = 0 if progress else self.replay_num
        if replay_start:
            if rn == 3:
                self.st_roll = True
            rn = (rn + 1) & 3
        self.replay_num = rn

        if di_v and di_type == UPDFC:
            self.cl_h, self.cl_d, self.fc_init = di_h, di_d, True
        return tx_ready, tx_accept


class DllRx:
    """Receive half of pcie_dll (B side)."""

    def __init__(self, c: Config):
        self.AL = c.ack_latency
        self.nrs = 0
        self.nak_sched = self.ack_pend = False
        self.ack_tmr = 0
        self.do_valid, self.do_type, self.do_seq = False, ACK, 0
        self.rx_valid, self.rx_hdr = False, 0
        self.st_bad = False

    def step(self, lr_v, lr_seq, lr_hdr, crc_ok):
        dist = (lr_seq - self.nrs) & M12
        good = lr_v and crc_ok and dist == 0
        dup = lr_v and crc_ok and dist >= 2048
        bad = lr_v and ((not crc_ok) or (dist != 0 and dist < 2048))
        send_nak = bad and not self.nak_sched
        send_ack = (not send_nak) and self.ack_pend and self.ack_tmr >= self.AL

        self.rx_valid = good
        self.st_bad = lr_v and not crc_ok
        self.do_valid = send_nak or send_ack
        self.do_type = NAK if send_nak else ACK
        self.do_seq = (self.nrs - 1) & M12
        if good:
            self.rx_hdr = lr_hdr
            self.nrs = (self.nrs + 1) & M12
            self.nak_sched = False
        if send_nak:
            self.nak_sched = True
        if send_nak or send_ack:
            self.ack_pend, self.ack_tmr = False, 0
        elif self.ack_pend and self.ack_tmr != 0xFF:
            self.ack_tmr += 1
        if good or dup:
            self.ack_pend = True


@dataclass
class Result:
    cfg: dict
    counters: dict = field(default_factory=dict)
    lat_sum: int = 0
    lat_max: int = 0
    rx_overflow: int = 0
    order_err: int = 0
    q_max: int = 0

    def derived(self) -> dict:
        c, n = self.counters, max(1, self.counters["cycles"])
        good = c["rx_good"]
        return {
            "tlp_per_cycle": good / n,
            "dw_per_cycle": c["rx_dw"] / n,
            "link_util": c["tx_beats"] / n,
            "retx_frac": (c["tx_beats"] - c["tx_new"]) / max(1, c["tx_beats"]),
            "lat_mean": self.lat_sum / good if good else 0.0,
        }

    def to_json(self) -> dict:
        d = asdict(self)
        d.update(self.derived())
        return d


def simulate(c: Config) -> Result:
    c.check()
    a, b = DllTx(c), DllRx(c)
    L = c.lat
    fwd = [(False, 0, 0, True)] * RING            # valid, seq, hdr, crc_ok
    rev = [(False, 0, 0, 0, 0)] * RING            # valid, type, seq, hfc, dfc
    cnt = dict.fromkeys(COUNTERS, 0)
    res = Result(cfg=asdict(c))
    # TB state on the B side: RX buffer, credit counters, FC sender, drain timer
    q = []
    q_dw = 0
    adv_h, adv_d = c.cred_h & 0xFF, c.cred_d & M12
    fc_pend = True
    drain_cnt = 0
    k_fwd = k_rev = 0
    src_idx = 0
    acc_time = [0] * 4096
    exp_idx = 0
    t_on, t_off = c.warmup, c.warmup + c.cycles
    seed = c.seed & M32
    fixed_len = c.tlp_len

    for t in range(t_off):
        win = t_on <= t < t_off
        fv, fseq, fhdr, fok = fwd[(t - L) % RING]
        rv, rtype, rseq, rh, rd = rev[(t - L) % RING]
        ln = fixed_len if fixed_len else (src_idx & 3) + 1
        hdr = ((src_idx & 0x3FFFFFFF) << 2) | (ln - 1)

        # values of registered outputs during this cycle
        a_lt = (a.lt_valid, a.lt_seq, a.lt_hdr)
        a_st = (a.st_start, a.st_tmo, a.st_roll, a.st_derr)
        b_rx = (b.rx_valid, b.rx_hdr)
        b_do = (b.do_valid, b.do_type, b.do_seq)
        b_bad = b.st_bad

        ready, accept = a.step(True, hdr, rv, rtype, rseq, rh, rd)
        b.step(fv, fseq, fhdr, fok)

        if win:
            cnt["cycles"] += 1
            cnt["tx_new"] += accept
            cnt["tx_stall"] += not ready
            cnt["tx_beats"] += a_lt[0]
            cnt["replay_nak"] += a_st[0] and not a_st[1]
            cnt["replay_tmo"] += a_st[0] and a_st[1]
            cnt["rollover"] += a_st[2]
            cnt["dllp_err"] += a_st[3]
            cnt["rx_bad_lcrc"] += b_bad
            cnt["nak_sent"] += b_do[0] and b_do[1] == NAK
            cnt["ack_sent"] += b_do[0] and b_do[1] == ACK
            if b_rx[0]:
                cnt["rx_good"] += 1
                cnt["rx_dw"] += (b_rx[1] & 3) + 1
        if accept:
            acc_time[src_idx & M12] = t
            src_idx += 1

        # ---- B-side testbench: delivery check, RX buffer, credits, DLLP mux
        if b_rx[0]:
            idx = (b_rx[1] >> 2) & 0x3FFFFFFF
            if idx != (exp_idx & 0x3FFFFFFF):
                res.order_err += 1
            exp_idx += 1
            if win:
                lat_v = t - acc_time[idx & M12]
                res.lat_sum += lat_v
                res.lat_max = max(res.lat_max, lat_v)
        adv_cur = (adv_h, adv_d)          # UpdateFC carries the register values
        pop = bool(q) and drain_cnt == 0
        if pop:
            plen = q.pop(0)
            q_dw -= plen
            adv_h = (adv_h + 1) & 0xFF
            adv_d = (adv_d + plen) & M12
            drain_cnt = c.drain - 1
        elif drain_cnt > 0:
            drain_cnt -= 1
        if b_rx[0]:
            plen = (b_rx[1] & 3) + 1
            q.append(plen)
            q_dw += plen
            if len(q) > c.cred_h or q_dw > c.cred_d:
                res.rx_overflow += 1
        res.q_max = max(res.q_max, len(q))

        fc_send = fc_pend and not b_do[0]
        if b_do[0]:
            drop = (mix32((((k_rev << 1) | 1) & M32) ^ seed) & 0xFFFFF) < c.dber_thr
            k_rev += 1
            rev_in = (False, 0, 0, 0, 0) if drop else (True, b_do[1], b_do[2], 0, 0)
        elif fc_send:
            rev_in = (True, UPDFC, 0, adv_cur[0], adv_cur[1])
        else:
            rev_in = (False, 0, 0, 0, 0)
        fc_pend = (fc_pend and not fc_send) or pop

        if a_lt[0]:
            corrupt = (mix32(((k_fwd << 1) & M32) ^ seed) & 0xFFFFF) < c.ber_thr
            k_fwd += 1
            fwd_in = (True, a_lt[1], a_lt[2], not corrupt)
        else:
            fwd_in = (False, 0, 0, True)
        fwd[t % RING] = fwd_in
        rev[t % RING] = rev_in

    res.counters = cnt
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for f in Config.__dataclass_fields__.values():
        ap.add_argument("--" + f.name.replace("_", "-"), type=int, default=f.default)
    ap.add_argument("--ber", type=float, help="P(TLP corrupted), overrides --ber-thr")
    ap.add_argument("--dber", type=float, help="P(ACK/NAK lost), overrides --dber-thr")
    a = ap.parse_args(argv)
    kw = {k: getattr(a, k) for k in Config.__dataclass_fields__}
    if a.ber is not None:
        kw["ber_thr"] = prob_to_thr(a.ber)
    if a.dber is not None:
        kw["dber_thr"] = prob_to_thr(a.dber)
    print(json.dumps(simulate(Config(**kw)).to_json(), indent=1))


if __name__ == "__main__":
    main()
