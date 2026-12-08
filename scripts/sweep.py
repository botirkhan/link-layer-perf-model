#!/usr/bin/env python3
"""Design-space sweeps with the cycle model; writes plots, CSV and a summary.

  python scripts/sweep.py            # full sweep (about a minute)
  python scripts/sweep.py --quick    # fewer points, for CI

Outputs: docs/plots/*.png, reports/sweep.csv, docs/sweep_results.md
"""
from __future__ import annotations

import argparse
import csv
import functools
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from model.analytic import ack_rtt, bound, fc_rtt, goodput_with_errors  # noqa: E402
from model.linkmodel import Config, prob_to_thr, simulate  # noqa: E402

print = functools.partial(print, flush=True)
# reference categorical palette (light), fixed order; text stays neutral
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17"]
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"


def run(kw):
    r = simulate(Config(**kw))
    d = r.to_json()
    out = dict(kw)
    out.update({k: d[k] for k in ("tlp_per_cycle", "dw_per_cycle", "link_util", "retx_frac", "lat_mean", "lat_max")})
    out.update({k: d["counters"][k] for k in ("replay_nak", "replay_tmo", "rollover", "ack_sent", "nak_sent", "rx_good")})
    return out


def grid(quick):
    pts = []
    cyc = 8000 if quick else 20000
    lats = [2, 8, 32] if quick else [2, 4, 8, 16, 32]
    for lat in lats:                                       # 1) replay-buffer sizing
        for rb in [2, 4, 8, 16, 32, 64]:
            pts.append(dict(study="rb", rb_depth=rb, lat=lat, cycles=cyc, replay_timeout=256))
    for lat in ([4, 16] if quick else [4, 8, 16]):         # 2) header-credit sizing (1-DW TLPs)
        for ch in [2, 4, 6, 8, 12, 16, 20, 24, 32, 40]:
            pts.append(dict(study="credits", rb_depth=64, lat=lat, cred_h=ch, tlp_len=1, cycles=cyc,
                            replay_timeout=256))
    seeds = [1] if quick else [1, 2, 3]
    for rb in [8, 16, 32]:                                 # 3) error rate
        for p in [0, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2]:
            for s in seeds:
                pts.append(dict(study="ber", rb_depth=rb, lat=8, ber_thr=prob_to_thr(p), seed=s, cycles=cyc))
    for al in [1, 2, 4, 8, 16, 32]:                        # 4) ACK coalescing
        for rb in [16, 32]:
            pts.append(dict(study="ack", rb_depth=rb, lat=8, ack_latency=al, cycles=cyc))
    for rt in [32, 128, 512]:                              # 5) ACK/NAK loss vs replay timeout
        for q in [0, 0.1, 0.3, 0.5, 0.7]:
            for s in seeds:
                pts.append(dict(study="dllp", rb_depth=16, lat=8, replay_timeout=rt, dber_thr=prob_to_thr(q),
                                seed=s, cycles=cyc))
    return pts


def mean_over_seeds(rows, keys):
    acc = {}
    for r in rows:
        k = tuple(r.get(x) for x in keys)
        acc.setdefault(k, []).append(r)
    out = []
    for k, rs in acc.items():
        m = dict(rs[0])
        for f in ("tlp_per_cycle", "link_util", "retx_frac", "lat_mean", "replay_nak", "replay_tmo", "rollover"):
            m[f] = sum(r[f] for r in rs) / len(rs)
        m["lat_max"] = max(r["lat_max"] for r in rs)
        out.append(m)
    return out


def style(ax, title, xlabel, ylabel):
    ax.set_title(title, loc="left", fontsize=11, color=INK)
    ax.set_xlabel(xlabel, color=INK2)
    ax.set_ylabel(ylabel, color=INK2)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color("#bbbbbb")
    ax.tick_params(colors=INK2)


def plots(rows, outdir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    outdir.mkdir(parents=True, exist_ok=True)

    # 1) throughput vs replay-buffer depth, model points + Little's-law bound
    rb = [r for r in rows if r["study"] == "rb"]
    lats = sorted({r["lat"] for r in rb})
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=130)
    for i, lat in enumerate(lats):
        pts = sorted((r["rb_depth"], r["tlp_per_cycle"]) for r in rb if r["lat"] == lat)
        xs, ys = zip(*pts)
        ax.plot(xs, ys, color=SERIES[i], lw=2, marker="o", ms=5, label=f"LAT={lat} (RTT {ack_rtt(lat, 6)})")
        ax.plot(xs, [bound(rb_depth=x, lat=lat)[0] for x in xs], color=SERIES[i], lw=1, ls="--", alpha=0.8)
    ax.set_xscale("log", base=2)
    ax.set_xticks([2, 4, 8, 16, 32, 64], ["2", "4", "8", "16", "32", "64"])
    style(ax, "Throughput vs replay-buffer depth (solid: cycle model, dashed: N / RTT bound)",
          "replay buffer entries (RB_DEPTH)", "TLPs delivered per cycle")
    ax.legend(frameon=False, fontsize=8, loc="lower right")
    fig.tight_layout()
    fig.savefig(outdir / "throughput_vs_rb_depth.png")
    plt.close(fig)

    # 2) throughput vs header credits
    cr = [r for r in rows if r["study"] == "credits"]
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=130)
    for i, lat in enumerate(sorted({r["lat"] for r in cr})):
        pts = sorted((r["cred_h"], r["tlp_per_cycle"]) for r in cr if r["lat"] == lat)
        xs, ys = zip(*pts)
        ax.plot(xs, ys, color=SERIES[i], lw=2, marker="o", ms=5, label=f"LAT={lat} (FC RTT {fc_rtt(lat)})")
        ax.plot(xs, [min(1, x / fc_rtt(lat)) for x in xs], color=SERIES[i], lw=1, ls="--", alpha=0.8)
    style(ax, "Throughput vs header credits, 1-DW TLPs (dashed: CH / FC-RTT bound)",
          "receiver header credits (CH)", "TLPs delivered per cycle")
    ax.legend(frameon=False, fontsize=8, loc="lower right")
    fig.tight_layout()
    fig.savefig(outdir / "throughput_vs_credits.png")
    plt.close(fig)

    # 3) goodput vs TLP error rate
    be = mean_over_seeds([r for r in rows if r["study"] == "ber"], ("rb_depth", "ber_thr"))
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=130)
    for i, n in enumerate(sorted({r["rb_depth"] for r in be})):
        pts = sorted((r["ber_thr"] / (1 << 20), r["tlp_per_cycle"]) for r in be if r["rb_depth"] == n)
        xs, ys = zip(*pts)
        x0 = bound(rb_depth=n, lat=8)[0]
        ax.plot([100 * x for x in xs], ys, color=SERIES[i], lw=2, marker="o", ms=5, label=f"RB={n}")
        ax.plot([100 * x for x in xs], [goodput_with_errors(x0, x, 8, n) for x in xs], color=SERIES[i], lw=1,
                ls="--", alpha=0.8)
    style(ax, "Goodput vs TLP corruption rate, LAT=8 (dashed: go-back-N estimate)",
          "TLPs corrupted on the link (%)", "TLPs delivered per cycle")
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(outdir / "goodput_vs_error_rate.png")
    plt.close(fig)

    # 4) ACK coalescing: reverse-link DLLPs vs throughput (two panels, one axis each)
    ak = [r for r in rows if r["study"] == "ack"]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.8), dpi=130)
    for i, n in enumerate(sorted({r["rb_depth"] for r in ak})):
        pts = sorted((r["ack_latency"], r["tlp_per_cycle"], r["ack_sent"] / max(1, r["rx_good"])) for r in ak
                     if r["rb_depth"] == n)
        xs, ys, zs = zip(*pts)
        a1.plot(xs, ys, color=SERIES[i], lw=2, marker="o", ms=5, label=f"RB={n}")
        a2.plot(xs, zs, color=SERIES[i], lw=2, marker="o", ms=5, label=f"RB={n}")
    for a in (a1, a2):
        a.set_xscale("log", base=2)
        a.set_xticks([1, 2, 4, 8, 16, 32], ["1", "2", "4", "8", "16", "32"])
    style(a1, "Throughput", "ACK_LATENCY (cycles)", "TLPs per cycle")
    style(a2, "ACK DLLPs per delivered TLP", "ACK_LATENCY (cycles)", "ACKs / TLP")
    a1.legend(frameon=False, fontsize=8)
    fig.suptitle("ACK coalescing trade-off, LAT=8", x=0.01, ha="left", fontsize=11, color=INK)
    fig.tight_layout()
    fig.savefig(outdir / "ack_coalescing.png")
    plt.close(fig)

    # 5) ACK/NAK loss vs replay timeout
    dl = mean_over_seeds([r for r in rows if r["study"] == "dllp"], ("replay_timeout", "dber_thr"))
    fig, ax = plt.subplots(figsize=(7, 4.2), dpi=130)
    for i, rt in enumerate(sorted({r["replay_timeout"] for r in dl})):
        pts = sorted((r["dber_thr"] / (1 << 20), r["tlp_per_cycle"]) for r in dl if r["replay_timeout"] == rt)
        xs, ys = zip(*pts)
        ax.plot([100 * x for x in xs], ys, color=SERIES[i], lw=2, marker="o", ms=5, label=f"REPLAY_TIMEOUT={rt}")
    style(ax, "Throughput vs ACK/NAK loss, RB=16, LAT=8", "ACK/NAK DLLPs lost (%)", "TLPs delivered per cycle")
    ax.legend(frameon=False, fontsize=8)
    fig.tight_layout()
    fig.savefig(outdir / "ack_loss_vs_timeout.png")
    plt.close(fig)


def summary(rows, wall, quick):
    L = ["# Sweep results", "",
         f"Generated by `scripts/sweep.py{' --quick' if quick else ''}` with the cycle model "
         f"({len(rows)} runs, {sum(r['cycles'] for r in rows):,} measured cycles, {wall:.0f} s). "
         "Throughput is TLPs delivered per cycle; 1.0 = link fully used. Defaults: ACK_LATENCY=6, 4-DW TLPs, "
         "127 header / 2047 data credits, receiver drains 1 TLP per cycle.", ""]
    rb = [r for r in rows if r["study"] == "rb"]
    L += ["## 1. Replay-buffer sizing", "",
          "Smallest power-of-two `RB_DEPTH` that reaches each throughput, from the cycle model, against "
          "the Little's-law bound `N / (2*LAT + ACK_LATENCY + 4)`.", "",
          "| LAT | ACK RTT (cycles) | RB for >=50% | RB for >=95% | Throughput at RB=8 | Bound at RB=8 | Max model/bound error |",
          "|---:|---:|---:|---:|---:|---:|---:|"]
    for lat in sorted({r["lat"] for r in rb}):
        rs = sorted((r for r in rb if r["lat"] == lat), key=lambda r: r["rb_depth"])
        f = lambda t: next((str(r["rb_depth"]) for r in rs if r["tlp_per_cycle"] >= t), "> 64")  # noqa: E731
        r8 = next(r for r in rs if r["rb_depth"] == 8)
        err = max(abs(r["tlp_per_cycle"] - bound(rb_depth=r["rb_depth"], lat=lat)[0]) /
                  bound(rb_depth=r["rb_depth"], lat=lat)[0] for r in rs)
        L.append(f"| {lat} | {ack_rtt(lat, 6)} | {f(0.5)} | {f(0.95)} | {r8['tlp_per_cycle']:.3f} | "
                 f"{bound(rb_depth=8, lat=lat)[0]:.3f} | {100 * err:.2f}% |")
    cr = [r for r in rows if r["study"] == "credits"]
    L += ["", "## 2. Header-credit sizing (1-DW TLPs, RB=64)", "",
          "| LAT | FC RTT (cycles) | CH for >=95% | Max model/bound error |", "|---:|---:|---:|---:|"]
    for lat in sorted({r["lat"] for r in cr}):
        rs = sorted((r for r in cr if r["lat"] == lat), key=lambda r: r["cred_h"])
        need = next((str(r["cred_h"]) for r in rs if r["tlp_per_cycle"] >= 0.95), "> 40")
        err = max(abs(r["tlp_per_cycle"] - min(1, r["cred_h"] / fc_rtt(lat))) / min(1, r["cred_h"] / fc_rtt(lat))
                  for r in rs)
        L.append(f"| {lat} | {fc_rtt(lat)} | {need} | {100 * err:.2f}% |")
    be = mean_over_seeds([r for r in rows if r["study"] == "ber"], ("rb_depth", "ber_thr"))
    L += ["", "## 3. TLP corruption (LAT=8, mean over seeds)", "",
          "| RB | Error rate | TLP/cycle | Go-back-N estimate | Retransmitted beats | NAK replays | Timer replays | Mean / max latency |",
          "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in sorted(be, key=lambda r: (r["rb_depth"], r["ber_thr"])):
        p = r["ber_thr"] / (1 << 20)
        est = goodput_with_errors(bound(rb_depth=r["rb_depth"], lat=8)[0], p, 8, r["rb_depth"])
        L.append(f"| {r['rb_depth']} | {100 * p:.1f}% | {r['tlp_per_cycle']:.3f} | {est:.3f} | "
                 f"{100 * r['retx_frac']:.1f}% | {r['replay_nak']:.0f} | {r['replay_tmo']:.0f} | "
                 f"{r['lat_mean']:.1f} / {r['lat_max']} |")
    ak = [r for r in rows if r["study"] == "ack"]
    L += ["", "## 4. ACK coalescing (LAT=8)", "",
          "| RB | ACK_LATENCY | TLP/cycle | ACKs per TLP |", "|---:|---:|---:|---:|"]
    for r in sorted(ak, key=lambda r: (r["rb_depth"], r["ack_latency"])):
        L.append(f"| {r['rb_depth']} | {r['ack_latency']} | {r['tlp_per_cycle']:.3f} | "
                 f"{r['ack_sent'] / max(1, r['rx_good']):.3f} |")
    dl = mean_over_seeds([r for r in rows if r["study"] == "dllp"], ("replay_timeout", "dber_thr"))
    L += ["", "## 5. ACK/NAK loss vs REPLAY_TIMEOUT (RB=16, LAT=8, mean over seeds)", "",
          "| REPLAY_TIMEOUT | ACK/NAK lost | TLP/cycle | Timer replays | Rollovers | Max latency |",
          "|---:|---:|---:|---:|---:|---:|"]
    for r in sorted(dl, key=lambda r: (r["replay_timeout"], r["dber_thr"])):
        L.append(f"| {r['replay_timeout']} | {100 * r['dber_thr'] / (1 << 20):.0f}% | {r['tlp_per_cycle']:.3f} | "
                 f"{r['replay_tmo']:.0f} | {r['rollover']:.1f} | {r['lat_max']} |")
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    pts = grid(a.quick)
    t0 = time.time()
    study = [p.pop("study") for p in pts]
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        rows = list(ex.map(run, pts, chunksize=4))
    for r, s in zip(rows, study):
        r["study"] = s
    wall = time.time() - t0
    print(f"[sweep] {len(rows)} runs in {wall:.1f} s")
    (ROOT / "reports").mkdir(exist_ok=True)
    keys = ["study"] + [k for k in rows[0] if k != "study"]
    allk = sorted({k for r in rows for k in r}, key=lambda k: keys.index(k) if k in keys else 99)
    with open(ROOT / "reports" / "sweep.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=allk)
        w.writeheader()
        w.writerows(rows)
    plots(rows, ROOT / "docs" / "plots")
    (ROOT / "docs" / "sweep_results.md").write_text(summary(rows, wall, a.quick), encoding="utf-8")
    print("[sweep] wrote docs/sweep_results.md, docs/plots/*.png, reports/sweep.csv")


if __name__ == "__main__":
    main()
