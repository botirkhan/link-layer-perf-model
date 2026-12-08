"""Model self-checks: closed-form timing, invariants, determinism, spec traceability."""
import random
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from model.analytic import ack_rtt, bound, fc_rtt  # noqa: E402
from model.linkmodel import Config, mix32, prob_to_thr, simulate  # noqa: E402


@pytest.mark.parametrize("lat,al,rb", [(1, 1, 2), (2, 6, 4), (4, 6, 8), (8, 3, 8), (16, 16, 16), (30, 6, 32)])
def test_replay_buffer_bound_is_exact_below_saturation(lat, al, rb):
    """With no errors, N < RTT, ample credits: throughput is exactly N / ack_rtt."""
    if rb >= ack_rtt(lat, al):
        pytest.skip("saturated")
    r = simulate(Config(rb_depth=rb, lat=lat, ack_latency=al, cycles=ack_rtt(lat, al) * 400, replay_timeout=1024))
    assert r.derived()["tlp_per_cycle"] == pytest.approx(rb / ack_rtt(lat, al), rel=2e-3)


@pytest.mark.parametrize("lat,ch", [(2, 3), (4, 5), (8, 7), (16, 11)])
def test_header_credit_bound_is_exact(lat, ch):
    r = simulate(Config(rb_depth=64, lat=lat, cred_h=ch, tlp_len=1, cycles=fc_rtt(lat) * 400, replay_timeout=1024))
    assert r.derived()["tlp_per_cycle"] == pytest.approx(ch / fc_rtt(lat), rel=2e-3)


def test_isolated_tlp_latency():
    """Unloaded one-way latency (TL accept -> TL RX valid) is LAT + 2."""
    for lat in (1, 5, 20):
        r = simulate(Config(rb_depth=2, lat=lat, cycles=2000))
        assert r.lat_max == lat + 2 and r.lat_sum == (lat + 2) * r.counters["rx_good"]


def test_full_link_rate_when_sized():
    r = simulate(Config(rb_depth=32, lat=8, cycles=5000))
    assert r.counters["rx_good"] == 5000 and r.counters["tx_stall"] == 0


def test_drain_bound():
    r = simulate(Config(rb_depth=32, lat=4, cred_h=16, drain=4, cycles=8000))
    assert r.derived()["tlp_per_cycle"] == pytest.approx(0.25, rel=2e-3)
    assert bound(rb_depth=32, lat=4, cred_h=16, drain=4)[1] == "receiver drain"


def random_cfg(rng):
    return Config(rb_depth=rng.choice([2, 4, 8, 16, 32, 64]), lat=rng.randint(1, 40),
                  ack_latency=rng.randint(1, 40), replay_timeout=rng.choice([16, 48, 128, 300]),
                  cred_h=rng.randint(1, 127), cred_d=rng.randint(4, 2047), drain=rng.randint(1, 5),
                  tlp_len=rng.randint(0, 4), ber_thr=prob_to_thr(rng.choice([0, 0.01, 0.1, 0.3])),
                  dber_thr=prob_to_thr(rng.choice([0, 0.1, 0.5])), seed=rng.randint(1, 1 << 30), cycles=4000)


@pytest.mark.parametrize("k", range(40))
def test_invariants_random(k):
    """Credits never overflow the receiver, delivery stays in order, the analytic
    bound is never beaten, and counters are consistent."""
    c = random_cfg(random.Random(k))
    r = simulate(c)
    n = r.counters
    assert r.rx_overflow == 0 and r.order_err == 0
    assert r.q_max <= c.cred_h
    assert n["tx_beats"] >= n["tx_new"] - 1          # every new TLP is sent (last may be in flight)
    assert n["rx_good"] <= n["tx_beats"]
    assert n["rx_bad_lcrc"] <= n["tx_beats"]
    if c.ber_thr == 0:
        assert n["rx_bad_lcrc"] == 0 and n["nak_sent"] == 0
    if c.ber_thr == 0 and c.dber_thr == 0:
        assert n["replay_nak"] == 0
    assert r.derived()["tlp_per_cycle"] <= bound(**vars(c))[0] + 0.01


def test_deterministic():
    c = Config(rb_depth=8, lat=6, ber_thr=prob_to_thr(0.05), dber_thr=prob_to_thr(0.2), seed=7, cycles=3000)
    assert simulate(c).to_json() == simulate(c).to_json()
    c2 = Config(**{**vars(c), "seed": 8})
    assert simulate(c).counters != simulate(c2).counters


def test_error_rates_hit_target():
    hits = sum((mix32((k << 1) ^ 12345) & 0xFFFFF) < prob_to_thr(0.05) for k in range(200000))
    assert hits / 200000 == pytest.approx(0.05, rel=0.03)


def test_spec_requirements_are_traced():
    """Every requirement ID in docs/spec.md has a row in docs/traceability.md and vice versa."""
    spec = (ROOT / "docs" / "spec.md").read_text(encoding="utf-8")
    trace = (ROOT / "docs" / "traceability.md").read_text(encoding="utf-8")
    pat = re.compile(r"\*\*((?:TX|RX|FC|CSR|CR|PERF)-\d+)\*\*")
    spec_ids = set(pat.findall(spec))
    trace_ids = set(re.findall(r"^\| ((?:TX|RX|FC|CSR|CR|PERF)-\d+) \|", trace, re.M))
    assert spec_ids, "no requirement IDs found in spec"
    assert spec_ids == trace_ids, (spec_ids ^ trace_ids)


def test_regression_configs_named_in_trace_exist():
    sys.path.insert(0, str(ROOT / "scripts"))
    from run_regression import CONFIGS
    trace = (ROOT / "docs" / "traceability.md").read_text(encoding="utf-8")
    for name in re.findall(r"`xcheck:(\w+)`", trace):
        assert name in CONFIGS, name
