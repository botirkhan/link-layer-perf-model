#!/usr/bin/env python3
"""Cross-check the Python performance model against the RTL, cycle for cycle.

  python scripts/run_regression.py                       # xsim, all configs, 3 seeds, + mutants
  python scripts/run_regression.py --seeds 1 --cycles 6000 --mutant-seeds 1
  python scripts/run_regression.py --sim verilator --variant BUG_NAK_IGNORED --expect fail

For every configuration and seed, tb/tb_link_perf.sv (two pcie_dll instances,
delay-line channels, finite RX buffer, APB counter block) and model/linkmodel.py
run the same system. All 13 hardware counters read over APB plus the TB's
latency / ordering / overflow statistics must match the model exactly.
Mutants (BUG_* defines in rtl/pcie_dll.sv) must produce at least one mismatch.

Writes (full xsim run only):  docs/test_results.md, docs/mutation_results.md,
reports/junit.xml, reports/regression.json
Exit code 0 only if every clean run matches and every mutant is caught
(or, with --variant/--expect, if the variant behaves as expected).
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from xml.sax.saxutils import escape

print = functools.partial(print, flush=True)
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from model.linkmodel import COUNTERS, Config, prob_to_thr, simulate  # noqa: E402

SOURCES = ["rtl/pcie_dll.sv", "rtl/dll_perf_csr.sv", "tb/tb_link_perf.sv"]

# name -> (description, Config overrides). Every regime the model has to get right.
CONFIGS = {
    "rb_limited":    ("RB=8, 4-cycle link: replay buffer limits throughput",
                      dict(rb_depth=8, lat=4)),
    "rb_sized":      ("RB=32, 8-cycle link: buffer covers the ACK round trip",
                      dict(rb_depth=32, lat=8)),
    "short_ack":     ("RB=4, 16-cycle link, ACK_LATENCY=2",
                      dict(rb_depth=4, lat=16, ack_latency=2)),
    "hdr_credits":   ("1-DW TLPs, 6 header credits: header-credit bound",
                      dict(rb_depth=32, lat=4, cred_h=6, tlp_len=1)),
    "data_credits":  ("4-DW TLPs, 27 data credits (not a multiple of 4): data-credit bound",
                      dict(rb_depth=32, lat=4, cred_d=27, tlp_len=4)),
    "slow_drain":    ("mixed 1-4 DW, 16/40 credits, drain 1 TLP per 3 cycles",
                      dict(rb_depth=16, lat=6, cred_h=16, cred_d=40, drain=3, tlp_len=0)),
    "ber_2pct":      ("RB=16, 8-cycle link, 2% TLP corruption (NAK replays)",
                      dict(rb_depth=16, lat=8, ber=0.02)),
    "ber_dllp_loss": ("RB=8, 8% TLP corruption + 10% ACK/NAK loss, REPLAY_TIMEOUT=64",
                      dict(rb_depth=8, lat=8, replay_timeout=64, ber=0.08, dber=0.10, tlp_len=0)),
    "ack_blackout":  ("60% ACK/NAK loss, REPLAY_TIMEOUT=32: timer replays + REPLAY_NUM rollover",
                      dict(rb_depth=8, lat=4, replay_timeout=32, ack_latency=4, dber=0.60)),
    "long_link":     ("RB=64, 32-cycle link, ACK_LATENCY=16, 1% corruption, credits + drain",
                      dict(rb_depth=64, lat=32, replay_timeout=256, ack_latency=16, ber=0.01,
                           cred_h=48, cred_d=160, drain=2, tlp_len=0)),
}
ERROR_CONFIGS = {"ber_2pct", "ber_dllp_loss", "ack_blackout", "long_link"}   # seed-dependent
MUTANT_CONFIGS = ["rb_limited", "data_credits", "slow_drain", "ber_dllp_loss", "ack_blackout"]
MUTANTS = {
    "BUG_LCRC_NO_SEQ":       "TX LCRC computed without the sequence number",
    "BUG_REPLAY_SKIP":       "replay starts one entry after the oldest unACKed TLP",
    "BUG_PURGE_OFF_BY_ONE":  "an ACK purges one replay-buffer entry fewer than it acknowledges",
    "BUG_TIMER_NO_RESET":    "replay timer not reset by an ACK that makes forward progress",
    "BUG_NAK_IGNORED":       "NAK purges the buffer but never starts a replay",
    "BUG_CREDIT_OFF_BY_ONE": "data-credit gate lets a TLP go out one DW over the limit",
    "BUG_RX_LCRC_IGNORED":   "receiver does not check the LCRC (corrupted TLPs delivered)",
    "BUG_RX_DUP_DELIVER":    "receiver delivers duplicate (already received) TLPs",
}
RESULT_RE = re.compile(r"PERF_RESULT (.*)")
CSR_RE = re.compile(r"CSR_RESULT checks=(\d+) fails=(\d+) nonzero_counter_reads=(\d+)")
TB_KEYS = ("lat_sum", "lat_max", "rx_overflow", "order_err", "q_max")


def make_cfg(name: str, seed: int, cycles: int) -> Config:
    ov = dict(CONFIGS[name][1])
    if "ber" in ov:
        ov["ber_thr"] = prob_to_thr(ov.pop("ber"))
    if "dber" in ov:
        ov["dber_thr"] = prob_to_thr(ov.pop("dber"))
    return Config(seed=seed, cycles=cycles, **ov)


def params(c: Config):
    return (c.rb_depth, c.replay_timeout, c.ack_latency)


def plusargs(c: Config) -> dict:
    return dict(LAT=c.lat, CH=c.cred_h, CD=c.cred_d, DRAIN=c.drain, LEN=c.tlp_len, BER=c.ber_thr,
                DBER=c.dber_thr, SEED=c.seed, WARM=c.warmup, CYC=c.cycles)


def tool(name):
    for cand in (name, name + ".bat", name + ".exe"):
        p = shutil.which(cand)
        if p:
            return p
    sys.exit(f"[run] ERROR: {name} not found on PATH (run Vivado settings64.bat or install Verilator)")


def sh(cmd, cwd, log):
    with open(log, "a", encoding="utf-8", errors="replace") as f:
        f.write("\n$ " + " ".join(map(str, cmd)) + "\n")
        f.flush()
        return subprocess.run([str(x) for x in cmd], cwd=cwd, stdout=f, stderr=subprocess.STDOUT,
                              shell=(os.name == "nt")).returncode


class Xsim:
    def __init__(self, build_root: Path):
        self.root = build_root

    def compile(self, variant):
        d = self.root / variant
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        cmd = [tool("xvlog"), "-sv"]
        if variant != "clean":
            cmd += ["-d", variant]
        rc = sh(cmd + [ROOT / s for s in SOURCES], d, d / "build.log")
        return rc == 0

    def elaborate(self, variant, p):
        d = self.root / variant
        snap = "s_{}_{}_{}".format(*p)
        opt = d / f"{snap}_elab.txt"
        opt.write_text("\n".join([
            "tb_link_perf", "-s", snap, "-timescale", "1ns/1ps", "--relax",
            "-generic_top", f"RB_DEPTH={p[0]}", "-generic_top", f"REPLAY_TIMEOUT={p[1]}",
            "-generic_top", f"ACK_LATENCY={p[2]}"]) + "\n")
        rc = sh([tool("xelab"), "-f", opt.name], d, d / f"{snap}_elab.log")
        return rc == 0

    def run(self, variant, c: Config, tag):
        d = self.root / variant
        snap = "s_{}_{}_{}".format(*params(c))
        opt = d / f"run_{tag}.txt"
        lines = ["-R"] + [f"-testplusarg {k}={v}" for k, v in plusargs(c).items()]
        opt.write_text("\n".join(lines) + "\n")
        log = d / f"run_{tag}.log"
        if log.exists():
            log.unlink()
        t0 = time.time()
        sh([tool("xsim"), snap, "-f", opt.name, "-log", f"xsim_{tag}.log"], d, log)
        return log.read_text(errors="replace"), time.time() - t0


class Verilator:
    def __init__(self, build_root: Path):
        self.root = build_root

    def compile(self, variant):
        (self.root / variant).mkdir(parents=True, exist_ok=True)
        return True

    def elaborate(self, variant, p):
        d = self.root / variant
        mdir = d / "obj_{}_{}_{}".format(*p)
        cmd = [tool("verilator"), "--binary", "--timing", "-Wno-fatal", "-Wno-lint", "-Wno-style",
               "--top-module", "tb_link_perf", "-Mdir", mdir, "-j", "4",
               f"-GRB_DEPTH={p[0]}", f"-GREPLAY_TIMEOUT={p[1]}", f"-GACK_LATENCY={p[2]}"]
        if variant != "clean":
            cmd.append(f"+define+{variant}")
        return sh(cmd + [ROOT / s for s in SOURCES], d, d / "build.log") == 0

    def run(self, variant, c: Config, tag):
        d = self.root / variant
        exe = d / "obj_{}_{}_{}".format(*params(c)) / "Vtb_link_perf"
        log = d / f"run_{tag}.log"
        if log.exists():
            log.unlink()
        t0 = time.time()
        sh([exe] + [f"+{k}={v}" for k, v in plusargs(c).items()], d, log)
        return log.read_text(errors="replace"), time.time() - t0


def run_csr_tb(args):
    """Directed APB checks of dll_perf_csr (tb/tb_csr.sv)."""
    d = Path(args.build) / "csr"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    log = d / "csr.log"
    srcs = [ROOT / "rtl/dll_perf_csr.sv", ROOT / "tb/tb_csr.sv"]
    if args.sim == "xsim":
        ok = (sh([tool("xvlog"), "-sv"] + srcs, d, log) == 0
              and sh([tool("xelab"), "tb_csr", "-s", "csr", "--relax"], d, log) == 0
              and sh([tool("xsim"), "csr", "-R"], d, log) == 0)
    else:
        ok = (sh([tool("verilator"), "--binary", "--timing", "-Wno-fatal", "-Wno-lint", "-Wno-style",
                  "--top-module", "tb_csr", "-Mdir", d / "obj"] + srcs, d, log) == 0
              and sh([d / "obj" / "Vtb_csr"], d, log) == 0)
    m = CSR_RE.search(log.read_text(errors="replace"))
    res = dict(ok=bool(ok and m and int(m.group(2)) == 0 and int(m.group(3)) > 0),
               checks=int(m.group(1)) if m else 0, fails=int(m.group(2)) if m else -1)
    print(f"[csr] directed APB checks: {res['checks']} run, {res['fails']} failed -> {'PASS' if res['ok'] else 'FAIL'}")
    return res


def parse(text):
    m = RESULT_RE.search(text)
    if not m:
        return None
    return {k: v for k, v in (kv.split("=") for kv in m.group(1).split())}


def compare(c: Config, rtl: dict | None):
    """Return (model_json, list of mismatch strings)."""
    model = simulate(c)
    mj = model.to_json()
    if rtl is None:
        return mj, ["no PERF_RESULT line (simulation failed or hung)"]
    errs = []
    # the TB echoes the run configuration it actually used; a difference means
    # the plusargs did not reach the simulation (an infrastructure error, not a DUT bug)
    for k, v in plusargs(c).items():
        got = rtl.get("cfg_" + ("len" if k == "LEN" else k.lower()))
        if got is None or int(got) != v:
            return mj, [f"CONFIG: TB ran with {k}={got}, requested {v}"]
    want_cfg = (c.rb_depth << 24) | (c.ack_latency << 16) | c.replay_timeout
    if int(rtl["id"], 16) != 0x4C4C0100:
        errs.append(f"ID {rtl['id']}")
    if int(rtl["cfg"], 16) != want_cfg:
        errs.append(f"CFG {rtl['cfg']} != {want_cfg:x}")
    for k in COUNTERS:
        if int(rtl[k]) != model.counters[k]:
            errs.append(f"{k}: rtl {rtl[k]} model {model.counters[k]}")
    for k in TB_KEYS:
        if int(rtl[k]) != getattr(model, k):
            errs.append(f"{k}: rtl {rtl[k]} model {getattr(model, k)}")
    if model.rx_overflow or model.order_err:
        errs.append("model itself reports overflow/order errors")
    return mj, errs


INFRA_ERR = ("CONFIG:", "no PERF_RESULT", "compile failed", "elaboration")


def infra_error(r):
    return any(e.startswith(INFRA_ERR) for e in r["errors"])


def caught(runs):
    """A mutant counts as caught only by a real counter/check difference."""
    return any(not r["ok"] for r in runs) and not any(infra_error(r) for r in runs)


def run_variant(sim, variant, jobs, workers):
    """jobs: list of (config name, seed, Config). Returns list of dicts."""
    if not sim.compile(variant):
        return [dict(variant=variant, config=n, seed=s, ok=False, errors=["compile failed"])
                for n, s, _ in jobs]
    for p in sorted({params(c) for _, _, c in jobs}):
        if not sim.elaborate(variant, p):
            return [dict(variant=variant, config=n, seed=s, ok=False, errors=[f"elaboration {p} failed"])
                    for n, s, _ in jobs]

    def one(job):
        name, seed, c = job
        text, secs = sim.run(variant, c, f"{name}_s{seed}")
        rtl = parse(text)
        mj, errs = compare(c, rtl)
        return dict(variant=variant, config=name, seed=seed, ok=not errs, errors=errs[:12],
                    sim_s=round(secs, 2), model=mj, rtl=rtl)

    # concurrent xsim runs of one snapshot share runtime files (plusargs leak
    # between runs), so xsim jobs run one at a time; Verilator binaries are independent
    if isinstance(sim, Xsim):
        workers = 1
    with ThreadPoolExecutor(max_workers=workers) as ex:
        out = list(ex.map(one, jobs))
    for r in out:
        tag = "match" if r["ok"] else "MISMATCH"
        print(f"[{variant}] {r['config']:14s} seed {r['seed']}: {tag}"
              + ("" if r["ok"] else "  " + "; ".join(r["errors"][:3])))
    return out


def jobs_for(names, seeds, cycles):
    out = []
    for n in names:
        for s in (range(1, seeds + 1) if n in ERROR_CONFIGS else [1]):
            out.append((n, s, make_cfg(n, s, cycles)))
    return out


def write_reports(clean, mutants, args, wall, csr):
    docs, rep = ROOT / "docs", ROOT / "reports"
    docs.mkdir(exist_ok=True)
    rep.mkdir(exist_ok=True)
    sim_name = "Vivado xsim" if args.sim == "xsim" else "Verilator"
    tot_cycles = sum(r["model"]["counters"]["cycles"] + r["model"]["cfg"]["warmup"] for r in clean)
    n_cmp = len(clean) * (len(COUNTERS) + len(TB_KEYS) + 2)
    lines = [
        "# Model vs RTL cross-check results",
        "",
        f"Generated by `scripts/run_regression.py` ({sim_name}, {args.cycles:,} measured cycles per run "
        f"after a 2,000-cycle warm-up, {args.seeds} seed(s) for error configs).",
        "",
        f"**{sum(r['ok'] for r in clean)} / {len(clean)} runs match exactly**: "
        f"{n_cmp:,} compared values (13 APB counters + ID/CFG + 5 TB statistics per run), "
        f"{tot_cycles:,} simulated cycles. Wall time {wall:.0f} s.",
        "",
        f"CSR block (`tb/tb_csr.sv`, directed APB3 checks of ID/CFG, COUNT_EN, CLEAR, read-only and unmapped "
        f"addresses): **{csr['checks'] - csr['fails']} / {csr['checks']} pass**.",
        "",
        "Retx = link beats minus new TLPs in the window (a beat in flight at a window edge can make this -1; shown as 0).",
        "",
        "| Config | Seed | Match | TLP/cycle | Link util | Retx | NAK replays | Timer replays | Rollovers | Mean / max latency | Sim s |",
        "|---|---:|:-:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in clean:
        m = r["model"]
        c = m["counters"]
        lines.append(
            f"| {r['config']} | {r['seed']} | {'yes' if r['ok'] else '**NO**'} | {m['tlp_per_cycle']:.4f} | "
            f"{m['link_util']:.4f} | {max(0, c['tx_beats'] - c['tx_new']):,} | {c['replay_nak']:,} | {c['replay_tmo']:,} | "
            f"{c['rollover']:,} | {m['lat_mean']:.1f} / {m['lat_max']} | {r.get('sim_s', 0)} |")
    lines += ["", "## Configurations", "", "| Config | What it exercises |", "|---|---|"]
    lines += [f"| {k} | {v[0]} |" for k, v in CONFIGS.items()]
    bad = [r for r in clean if not r["ok"]]
    if bad:
        lines += ["", "## Mismatches", ""]
        lines += [f"- {r['config']} seed {r['seed']}: " + "; ".join(r["errors"]) for r in bad]
    (docs / "test_results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    if mutants:
        ml = ["# Mutation results", "",
              "Each bug from `rtl/pcie_dll.sv` is compiled in with `-d BUG_...` and run on the configs "
              f"{', '.join('`' + c + '`' for c in MUTANT_CONFIGS)} ({args.mutant_seeds} seed(s) each for error configs). "
              "A mutant is *caught* when at least one run no longer matches the model, and every run used the requested configuration (the TB echoes it).", "",
              "| Mutant | What it breaks | Caught | Runs that differ | Example difference |", "|---|---|:-:|---:|---|"]
        for v, runs in mutants.items():
            nbad = sum(not r["ok"] for r in runs)
            ex = next((r for r in runs if not r["ok"]), None)
            exs = f"{ex['config']}: {ex['errors'][0]}" if ex else ""
            ml.append(f"| `{v}` | {MUTANTS[v]} | {'yes' if caught(runs) else '**no**'} | {nbad} / {len(runs)} | {exs} |")
        (docs / "mutation_results.md").write_text("\n".join(ml) + "\n", encoding="utf-8")

    cases = [("csr.directed_apb", csr["ok"], "" if csr["ok"] else f"{csr['fails']} CSR checks failed")]
    for r in clean:
        cases.append((f"clean.{r['config']}.s{r['seed']}", r["ok"], "; ".join(r["errors"])))
    for v, runs in mutants.items():
        hit = caught(runs)
        cases.append((f"mutant.{v}", hit, "" if hit else "mutant not detected (or infrastructure error)"))
    x = [f'<testsuite name="link-perf-crosscheck" tests="{len(cases)}" '
         f'failures="{sum(not ok for _, ok, _ in cases)}">']
    for n, ok, msg in cases:
        x.append(f'  <testcase name="{escape(n)}">' + ("" if ok else f'<failure message="{escape(msg)}"/>')
                 + "</testcase>")
    x.append("</testsuite>")
    (rep / "junit.xml").write_text("\n".join(x) + "\n", encoding="utf-8")
    slim = lambda rs: [{k: v for k, v in r.items() if k != "rtl"} for r in rs]  # noqa: E731
    (rep / "regression.json").write_text(json.dumps(
        dict(sim=sim_name, cycles=args.cycles, seeds=args.seeds, wall_s=round(wall, 1), csr=csr,
             clean=slim(clean), mutants={k: slim(v) for k, v in mutants.items()}), indent=1), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", choices=["xsim", "verilator"], default="xsim")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--cycles", type=int, default=20000)
    ap.add_argument("--mutant-seeds", type=int, default=1)
    ap.add_argument("--no-mutate", action="store_true")
    ap.add_argument("--configs", nargs="*", default=list(CONFIGS))
    ap.add_argument("--variant", help="run only this variant (clean or BUG_*) and check --expect")
    ap.add_argument("--expect", choices=["pass", "fail"])
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--build", default=str(ROOT / "build" / "sim"))
    args = ap.parse_args()
    sim = (Xsim if args.sim == "xsim" else Verilator)(Path(args.build))
    t0 = time.time()

    if args.variant:
        if args.variant == "clean" and not run_csr_tb(args)["ok"]:
            print("[run] CSR checks failed")
            sys.exit(1)
        names = args.configs if args.variant == "clean" else MUTANT_CONFIGS
        res = run_variant(sim, args.variant, jobs_for(names, args.seeds if args.variant == "clean"
                                                     else args.mutant_seeds, args.cycles), args.workers)
        passed = all(r["ok"] for r in res)
        infra = [r for r in res if infra_error(r)]
        print(f"[run] {args.variant}: {'all runs match the model' if passed else 'mismatch detected'}")
        want = args.expect or ("pass" if args.variant == "clean" else "fail")
        ok = (passed if want == "pass" else caught(res)) and not infra
        if infra:
            print(f"[run] INFRASTRUCTURE ERROR in {len(infra)} run(s): {infra[0]['errors'][0]}")
        print(f"[run] expected {want}: {'OK' if ok else 'UNEXPECTED'}")
        sys.exit(0 if ok else 1)

    csr = run_csr_tb(args)
    clean = run_variant(sim, "clean", jobs_for(args.configs, args.seeds, args.cycles), args.workers)
    mutants = {}
    if not args.no_mutate:
        for v in MUTANTS:
            mutants[v] = run_variant(sim, v, jobs_for(MUTANT_CONFIGS, args.mutant_seeds, args.cycles),
                                     args.workers)
            print(f"[run] {v}: {'CAUGHT' if caught(mutants[v]) else 'NOT CAUGHT'}")
    wall = time.time() - t0
    write_reports(clean, mutants, args, wall, csr)
    ok = csr["ok"] and all(r["ok"] for r in clean) and all(caught(rs) for rs in mutants.values())
    print(f"[run] clean {sum(r['ok'] for r in clean)}/{len(clean)} match; mutants caught "
          f"{sum(caught(rs) for rs in mutants.values())}/{len(mutants)}; "
          f"{'PASS' if ok else 'FAIL'} ({wall:.0f} s)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
