"""Closed-form throughput bounds for the link in model/linkmodel.py.

Timing (derived from rtl/pcie_dll.sv and the testbench channel, checked by
tests/test_model.py against the cycle model):

* ACK round trip: a replay-buffer slot filled at cycle t0 is freed at
  t0 + 2*LAT + ACK_LATENCY + 4  (1 output register, LAT forward, 1 RX register,
  ACK_LATENCY coalescing wait, 1 DLLP register, LAT back, 1 pointer update).
* Credit round trip: a credit consumed at cycle t0 can be reused at
  t0 + 2*LAT + 5  (output reg, LAT, RX reg, buffer pop, FC register, LAT, CL update).

Little's law then bounds throughput (TLPs per cycle) by each window:
  replay buffer   N    / (2*LAT + ACK_LATENCY + 4)
  header credits  CH   / (2*LAT + 5)
  data credits    CD   / (LEN * (2*LAT + 5))
  receiver drain  1 / DRAIN,   link  1
"""
from __future__ import annotations

import math


def ack_rtt(lat: int, ack_latency: int) -> int:
    return 2 * lat + ack_latency + 4


def fc_rtt(lat: int) -> int:
    return 2 * lat + 5


def bound(rb_depth=8, lat=4, ack_latency=6, cred_h=127, cred_d=2047, drain=1, tlp_len=4, **_):
    """Upper bound on TLPs/cycle and the name of the limiting resource."""
    ln = tlp_len if tlp_len else 2.5
    lims = {
        "link": 1.0,
        "replay buffer": rb_depth / ack_rtt(lat, ack_latency),
        "header credits": cred_h / fc_rtt(lat),
        "data credits": cred_d / (ln * fc_rtt(lat)),
        "receiver drain": 1.0 / drain,
    }
    k = min(lims, key=lims.get)
    return min(1.0, lims[k]), k


def min_rb_depth(lat: int, ack_latency: int, target: float = 1.0) -> int:
    """Smallest power-of-two replay buffer whose bound reaches `target` TLPs/cycle."""
    need = target * ack_rtt(lat, ack_latency)
    return max(2, 1 << math.ceil(math.log2(need)))


def min_hdr_credits(lat: int, target: float = 1.0) -> int:
    return math.ceil(target * fc_rtt(lat))


def goodput_with_errors(x0: float, p: float, lat: int, rb_depth: int) -> float:
    """Go-back-N approximation: each corrupted TLP wastes the TLPs sent behind it
    before the NAK arrives (about x0*(2*LAT+3), at most the buffer), plus itself."""
    wasted = min(rb_depth, x0 * (2 * lat + 3))
    return x0 * (1 - p) / (1 + p * wasted)
