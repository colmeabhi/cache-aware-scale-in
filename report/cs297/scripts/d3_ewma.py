"""D1 figure: the repository's own PodHistory (cacheaware/scoring.py) on two
synthetic pods, compared with the lifetime hit rate vLLM's counters give.

  (a) hits stop:  2,000 prompt tokens still arrive every 5 s cycle, but after
                  t = 100 s none of them hit (the pod's prefixes went out of use).
  (b) pod idles:  after t = 100 s no requests arrive at all.

    PYTHONPATH=. python3 report/cs297/scripts/d3_ewma.py
"""
from __future__ import annotations

import json
import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from cacheaware.scoring import PodHistory, cache_value, deletion_cost, worth_patching
from cacheaware.vllm_metrics import VllmSample

OUT = pathlib.Path(__file__).resolve().parent.parent


def trace(tokens_after: float, rate_after: float, cycles: int = 40):
    queries = hits = 0.0
    hist = PodHistory()
    rows, patched, patches = [], None, 0
    for cycle in range(cycles):
        cold = cycle >= 20
        tok = tokens_after if cold else 2000.0
        rate = rate_after if cold else 0.9
        queries += tok
        hits += tok * rate
        recent = hist.update(VllmSample(kv_usage=0.0 if cold else 0.4, prefix_queries=queries, prefix_hits=hits))
        cost = deletion_cost(cache_value(recent, 0.0 if cold else 0.4))
        if worth_patching(patched, cost):
            patched, patches = cost, patches + 1
        rows.append({"t": cycle * 5, "lifetime": hits / queries, "recent": recent, "cost": cost})
    return rows, patches


hits_stop, p1 = trace(tokens_after=2000.0, rate_after=0.0)
idle, p2 = trace(tokens_after=0.0, rate_after=0.0)

fig, axes = plt.subplots(1, 2, figsize=(9.0, 3.1), sharey=True)
for ax, rows, title in ((axes[0], hits_stop, "(a) requests continue, hits stop at t = 100 s"),
                        (axes[1], idle, "(b) pod goes idle at t = 100 s")):
    t = [r["t"] for r in rows]
    ax.plot(t, [r["lifetime"] for r in rows], color="#de2d26", label="lifetime hit rate (raw counters)")
    ax.plot(t, [r["recent"] for r in rows], color="#3182bd", ls="--", label="recent hit rate (deltas + EWMA)")
    ax.axvline(100, color="grey", ls=":", lw=1)
    ax.set_title(title, fontsize=9)
    ax.set_xlabel("time (s), one controller cycle every 5 s")
    ax.set_ylim(0, 1)
axes[1].text(105, 0.80, "both stay at 0.90: idle intervals\n(< 256 tokens) teach nothing", fontsize=8, color="grey")
axes[0].set_ylabel("prefix-cache hit rate")
axes[0].legend(frameon=False, fontsize=7, loc="center left")
fig.tight_layout()
fig.savefig(OUT / "figures" / "d3_ewma.pdf", bbox_inches="tight")

summary = {
    "hits_stop": {"patches_in_40_cycles": p1,
                  "recent_after_1_4_8_cold_cycles": [hits_stop[20 + k]["recent"] for k in (0, 3, 7)],
                  "lifetime_after_20_cold_cycles": hits_stop[-1]["lifetime"],
                  "cost_before_after": [hits_stop[19]["cost"], hits_stop[-1]["cost"]]},
    "idle": {"patches_in_40_cycles": p2,
             "recent_at_end": idle[-1]["recent"],
             "cost_before_after": [idle[19]["cost"], idle[-1]["cost"]]},
    "rows": {"hits_stop": hits_stop, "idle": idle},
}
(OUT / "data" / "d3_ewma.json").write_text(json.dumps(summary, indent=1))
print({k: v for k, v in summary.items() if k != "rows"})
