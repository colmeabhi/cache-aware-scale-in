"""Which replica should go? A trace-driven comparison of victim selectors.

Run from the repo root:

    PYTHONPATH=. python3 report/cs297/scripts/selector_sim.py

The simulation reuses the repository's own code wherever it can:
  * routing   : cacheaware.router.Ring (consistent hashing, 64 vnodes per pod)
  * scoring   : cacheaware.scoring.PodHistory + cache_value + deletion_cost,
                fed cumulative counters every 5 s, as the controller does

Model of one replica: an LRU cache of whole prefix groups, capacity =
floor(KV budget / prefix length). A request for a cached group is a hit for
all L prefix tokens; otherwise it is a miss, its L tokens are prefilled and the
group is inserted (evicting the least recently used group if full).

For every seed one request trace is generated (Zipf group popularity, Poisson
arrivals). Three replicas serve the warm-up part of the trace. Then, for EACH
possible victim, the same remaining trace is replayed on the two survivors
(counterfactual). The same trace is also replayed on all three replicas with no
scale-in. "Extra prefill" in each 30 s window is the prefix tokens missed after
removing the victim MINUS the prefix tokens that would have been missed anyway
had all three replicas stayed up; this matters for workloads that already
evict before scale-in.

Selectors compared at the moment of scale-in:
  random     : Kubernetes' default modelled as a uniform pick (mean of the 3)
  prototype  : lowest deletion cost from the repo's score (0.7 hit + 0.3 usage)
  tokens/s   : lowest EWMA of cached tokens served per second (Δhits / Δt)
  oracle     : the victim whose removal really caused the fewest miss tokens
KV usage is fed as 0, because vLLM counts finished requests' cached blocks as
free (observed on the first cloud run); see Chapter 2.
"""
from __future__ import annotations

import json
import pathlib
from collections import OrderedDict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from cacheaware.router import Ring
from cacheaware.scoring import PodHistory, cache_value, deletion_cost
from cacheaware.vllm_metrics import VllmSample

OUT = pathlib.Path(__file__).resolve().parent.parent
KV_TOKENS = {"A100-80GB": 427_246, "L4": 42_724}          # from cost_model.py
PREFILL_TOK_PER_S = {"A100-80GB": 312e12 * 0.5 / (2 * 8e9),  # tokens/s at 50 % MFU
                     "L4": 121e12 * 0.5 / (2 * 8e9)}

RATE = 4.0          # requests per second (the benchmark default)
WARM = 600.0        # seconds of warm-up on 3 replicas
MEASURE = 600.0     # seconds measured after scale-in
INTERVAL = 5.0      # controller cycle
WINDOW = 30.0       # reporting window
ALPHA = 0.3
SEEDS = 100

WORKLOADS = {
    "control-8x4500": dict(G=8, L=4500, s=1.0, gpu="L4",
                           label="8 x 4,500 tokens, L4 (fits 2 replicas; control)"),
    "fits-everywhere": dict(G=16, L=1600, s=1.0, gpu="A100-80GB",
                            label="16 x 1,600 tokens, A100 (first cloud run)"),
    "fits-3-not-2": dict(G=24, L=4500, s=1.0, gpu="L4",
                         label="24 x 4,500 tokens, L4 (fits 3 replicas, not 2)"),
    "fits-3-not-2-s1.5": dict(G=24, L=4500, s=1.5, gpu="L4",
                              label="same, Zipf s = 1.5"),
    "exceeds-3": dict(G=64, L=4000, s=1.0, gpu="L4",
                      label="64 x 4,000 tokens, L4 (exceeds 3 replicas)"),
}


class Replica:
    def __init__(self, capacity_groups: int):
        self.cap = capacity_groups
        self.lru: OrderedDict[int, None] = OrderedDict()
        self.queries = 0.0
        self.hits = 0.0

    def serve(self, g: int, L: int) -> bool:
        self.queries += L
        if g in self.lru:
            self.lru.move_to_end(g)
            self.hits += L
            return True
        self.lru[g] = None
        if len(self.lru) > self.cap:
            self.lru.popitem(last=False)
        return False

    def clone(self) -> "Replica":
        r = Replica(self.cap)
        r.lru = OrderedDict(self.lru)
        r.queries, r.hits = self.queries, self.hits
        return r


def make_ring(names):
    ring = Ring()
    ring.set_pods({n: f"http://{n}" for n in names})
    return ring


def run_seed(seed: int, G: int, L: int, s: float, gpu: str):
    rng = np.random.default_rng(seed)
    w = 1.0 / np.arange(1, G + 1) ** s
    w /= w.sum()
    n = rng.poisson(RATE * (WARM + MEASURE))
    times = np.sort(rng.uniform(0, WARM + MEASURE, n))
    groups = rng.choice(G, size=n, p=w)
    cap = max(1, KV_TOKENS[gpu] // L)

    names = [f"vllm-{seed}-{i}" for i in range(3)]
    ring = make_ring(names)
    owner = {g: ring.candidates(f"group-{g}")[0] for g in range(G)}
    reps = {nm: Replica(cap) for nm in names}
    hist = {nm: PodHistory() for nm in names}
    tps = {nm: None for nm in names}
    last = {nm: (0.0, 0.0) for nm in names}
    next_tick = INTERVAL

    i = 0
    while i < n and times[i] < WARM:
        while times[i] >= next_tick:                      # controller cycle(s)
            for nm in names:
                r = reps[nm]
                hist[nm].update(VllmSample(kv_usage=0.0, prefix_queries=r.queries, prefix_hits=r.hits),
                                alpha=ALPHA)
                rate = (r.hits - last[nm][1]) / INTERVAL
                tps[nm] = rate if tps[nm] is None else ALPHA * rate + (1 - ALPHA) * tps[nm]
                last[nm] = (r.queries, r.hits)
            next_tick += INTERVAL
        reps[owner[groups[i]]].serve(int(groups[i]), L)
        i += 1
    start = i

    cost = {nm: deletion_cost(cache_value(hist[nm].recent_hit_rate, 0.0)) for nm in names}
    pick_proto = min(names, key=lambda nm: (cost[nm], nm))
    pick_tps = min(names, key=lambda nm: (tps[nm] or 0.0, nm))

    # partition-aware: popularity mass that cannot stay cached on the survivors' hash partitions
    def overflow(victim):
        surv = [nm for nm in names if nm != victim]
        r2 = make_ring(surv)
        tot = 0.0
        for nm in surv:
            gs = sorted([g for g in range(G) if r2.candidates(f"group-{g}")[0] == nm], key=lambda g: -w[g])
            tot += float(w[gs[cap:]].sum())
        return tot
    pick_part = min(names, key=lambda nm: (overflow(nm), nm))

    nwin = int(MEASURE // WINDOW)
    # counterfactual with no scale-in: misses that would have happened anyway
    reps3 = {nm: reps[nm].clone() for nm in names}
    base = np.zeros(nwin)
    for j in range(start, n):
        g = int(groups[j])
        if not reps3[owner[g]].serve(g, L):
            base[min(nwin - 1, int((times[j] - WARM) // WINDOW))] += L
    series = {}
    for victim in names:
        surv = [nm for nm in names if nm != victim]
        ring2 = make_ring(surv)
        own2 = {g: ring2.candidates(f"group-{g}")[0] for g in range(G)}
        reps2 = {nm: reps[nm].clone() for nm in surv}
        miss = np.zeros(nwin)
        for j in range(start, n):
            g = int(groups[j])
            if not reps2[own2[g]].serve(g, L):
                k = min(nwin - 1, int((times[j] - WARM) // WINDOW))
                miss[k] += L
        series[victim] = miss - base
    damage = {nm: series[nm].sum() for nm in names}
    oracle = min(names, key=lambda nm: damage[nm])
    return {
        "random": np.mean([series[nm] for nm in names], axis=0),
        "prototype": series[pick_proto],
        "tokens/s": series[pick_tps],
        "oracle": series[oracle],
        "partition": series[pick_part],
        "worst": series[max(names, key=lambda nm: damage[nm])],
        "proto_is_oracle": damage[pick_proto] == damage[oracle],
        "tps_is_oracle": damage[pick_tps] == damage[oracle],
        "costs": sorted(cost.values()),
        "cap_groups": cap,
    }


results = {}
for key, wl in WORKLOADS.items():
    runs = [run_seed(seed, wl["G"], wl["L"], wl["s"], wl["gpu"]) for seed in range(SEEDS)]
    tok_s = PREFILL_TOK_PER_S[wl["gpu"]]
    pols = ["random", "prototype", "tokens/s", "partition", "oracle", "worst"]
    mean_series = {p: np.mean([r[p] for r in runs], axis=0) for p in pols}
    total_gpu_s = {p: float(mean_series[p].sum() / tok_s) for p in pols}
    gap = mean_series["random"] - mean_series["oracle"]
    rnd = mean_series["random"]
    # gap in the first window vs. the "steady" gap (mean of the last 5 windows), as % of the default.
    # None when the default's own extra prefill in those windows is negligible (< 1 GPU-ms per window).
    def pct(num, den):
        return float(100 * num / den) if den / tok_s > 1e-3 else None
    first_gap_pct = pct(gap[0], rnd[0])
    steady_gap_pct = pct(gap[-5:].mean(), rnd[-5:].mean())
    steady_gap_by = {p: pct((rnd - mean_series[p])[-5:].mean(), rnd[-5:].mean())
                     for p in ["prototype", "tokens/s", "partition", "oracle"]}
    results[key] = {
        "label": wl["label"], "G": wl["G"], "L": wl["L"], "s": wl["s"], "gpu": wl["gpu"],
        "cap_groups": runs[0]["cap_groups"],
        "extra_prefill_gpu_s": total_gpu_s,
        "first_window_gpu_s": {p: float(mean_series[p][0] / tok_s) for p in pols},
        "last_window_gpu_s": {p: float(mean_series[p][-1] / tok_s) for p in pols},
        "prototype_matches_oracle": float(np.mean([r["proto_is_oracle"] for r in runs])),
        "tokens_s_matches_oracle": float(np.mean([r["tps_is_oracle"] for r in runs])),
        "median_cost_spread": float(np.median([r["costs"][-1] - r["costs"][0] for r in runs])),
        "first_gap_pct": first_gap_pct,
        "steady_gap_pct": steady_gap_pct,
        "steady_gap_pct_by_selector": steady_gap_by,
        "series_gpu_s": {p: (mean_series[p] / tok_s).tolist() for p in pols},
    }

# ---- figure: per-window extra prefill after scale-in ---------------------
fig, axes = plt.subplots(1, 3, figsize=(10, 3.0), sharey=False)
style = {"random": ("#de2d26", "-"), "prototype": ("#756bb1", "--"),
         "tokens/s": ("#31a354", "-."), "partition": ("#fd8d3c", (0, (5, 1, 1, 1))),
         "oracle": ("#3182bd", ":")}
for ax, key in zip(axes, ["control-8x4500", "fits-3-not-2", "exceeds-3"]):
    r = results[key]
    t = np.arange(len(r["series_gpu_s"]["random"])) * WINDOW + WINDOW
    for p, (c, ls) in style.items():
        lab = {"random": "default (random)", "prototype": "prototype score",
               "tokens/s": "cached tokens/s", "partition": "partition-aware",
               "oracle": "oracle"}[p]
        ax.plot(t, r["series_gpu_s"][p], linestyle=ls, color=c, marker="o", ms=2.5, label=lab)
    ax.set_title(r["label"], fontsize=8)
    ax.set_ylim(bottom=0)
    ax.set_xlabel("seconds after scale-in")
axes[0].set_ylabel("extra prefill (GPU-s per 30 s)")
axes[0].legend(frameon=False, fontsize=7)
fig.tight_layout()
fig.savefig(OUT / "figures" / "d2_selector_timeseries.pdf", bbox_inches="tight")

# ---- LaTeX rows ----------------------------------------------------------------
fmt = lambda v: "--" if v is None else f"{v:.0f}\\%"
rows = []
for key, r in results.items():
    g = r["extra_prefill_gpu_s"]
    sg = r["steady_gap_pct_by_selector"]
    rows.append(f"{r['G']} $\\times$ {r['L']:,}, {r['gpu'].split('-')[0]}, $s={r['s']}$ & {r['cap_groups']} & "
                f"{g['random']:.1f} & {g['prototype']:.1f} & {g['tokens/s']:.1f} & {g['partition']:.1f} & {g['oracle']:.1f} & "
                f"{100*r['prototype_matches_oracle']:.0f}\\% & {100*r['tokens_s_matches_oracle']:.0f}\\% & "
                f"{fmt(sg['oracle'])} & {fmt(sg['tokens/s'])} \\\\")
(OUT / "data" / "selector_sim_rows.tex").write_text(
    "% generated by scripts/selector_sim.py; do not edit by hand\n"
    "\\newcommand{\\TabSelectorRows}{" + "\n".join(rows) + "}\n")
(OUT / "data" / "selector_sim.json").write_text(json.dumps(results, indent=1))
for key, r in results.items():
    print(key, "cap", r["cap_groups"], "gpu_s", {k: round(v, 2) for k, v in r["extra_prefill_gpu_s"].items()},
          "first", {k: round(v, 2) for k, v in r["first_window_gpu_s"].items()},
          "last", {k: round(v, 2) for k, v in r["last_window_gpu_s"].items()},
          "proto==oracle", r["prototype_matches_oracle"], "tps==oracle", r["tokens_s_matches_oracle"],
          "spread", r["median_cost_spread"], "gap% first/steady", r["first_gap_pct"], r["steady_gap_by"] if False else r["steady_gap_pct_by_selector"])
