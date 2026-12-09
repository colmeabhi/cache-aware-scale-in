"""D2: analytical cost model for cache-aware scale-in.

Every number in Chapter 5 of the report comes from this script. Run:

    python3 report/cs297/scripts/cost_model.py

It writes figures to report/cs297/figures/ and the raw numbers to
report/cs297/data/cost_model.json and report/cs297/data/cost_model_tables.tex.

Assumptions (stated in the report):
  * prefill FLOPs ~= 2 * params * prompt tokens  (Kaplan et al. 2020)
  * model FLOPs utilisation (MFU) during prefill = 0.5
  * Llama 3 8B: 8.0e9 params, 32 layers, 8 KV heads, head_dim 128, FP16
  * vLLM gpu_memory_utilization = 0.9; weights 16 GB
  * prefix-affinity routing = each prefix group hashed to one replica
"""
from __future__ import annotations

import json
import pathlib

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker
import numpy as np

HERE = pathlib.Path(__file__).resolve().parent
FIG = HERE.parent / "figures"
DATA = HERE.parent / "data"
FIG.mkdir(exist_ok=True)
DATA.mkdir(exist_ok=True)

PARAMS = 8.0e9
LAYERS, KV_HEADS, HEAD_DIM, BYTES = 32, 8, 128, 2
MFU = 0.5
WEIGHTS_GB = 16.0
GPU_UTIL = 0.9
GPUS = {  # dense FP16/BF16 tensor TFLOPS, memory GB
    "L4": (121e12, 24),
    "A10G": (125e12, 24),
    "A100-80GB": (312e12, 80),
    "H100 SXM": (989e12, 80),
}

plt.rcParams.update({"font.size": 10, "figure.dpi": 150, "savefig.bbox": "tight"})
OUT: dict = {}


def kv_bytes_per_token() -> int:
    return 2 * LAYERS * KV_HEADS * HEAD_DIM * BYTES


def prefill_seconds(tokens: float, tflops: float) -> float:
    return 2 * PARAMS * tokens / (tflops * MFU)


def kv_budget_tokens(mem_gb: float) -> float:
    free = mem_gb * GPU_UTIL - WEIGHTS_GB
    return max(0.0, free * 1e9 / kv_bytes_per_token())


# ---- 1. cost of one lost prefix -------------------------------------------
kvb = kv_bytes_per_token()
OUT["kv_bytes_per_token"] = kvb
lengths = np.array([256, 512, 1024, 1600, 2048, 4096, 8192])
OUT["prefill_seconds"] = {g: {int(L): prefill_seconds(L, f) for L in lengths} for g, (f, _) in GPUS.items()}
OUT["kv_budget_tokens"] = {g: kv_budget_tokens(m) for g, (_, m) in GPUS.items()}

fig, ax = plt.subplots(figsize=(5.5, 3.4))
xs = np.linspace(128, 8192, 200)
for g, (f, _) in GPUS.items():
    ax.plot(xs, [prefill_seconds(x, f) * 1000 for x in xs], label=g)
ax.axvline(1600, color="grey", ls=":", lw=1)
ax.text(1650, ax.get_ylim()[1] * 0.9, "repo default\nprefix (1,600)", fontsize=8, color="grey")
ax.set_xlabel("shared prefix length (tokens)")
ax.set_ylabel("extra prefill per miss (ms)")
ax.set_title("Cost of re-computing one lost prefix, Llama 3 8B")
ax.legend(frameon=False)
fig.savefig(FIG / "d2_prefill_cost.pdf")
plt.close(fig)

# ---- 2. working set vs KV budget -------------------------------------------
configs = {
    "first cloud run (16 x 1,600)": 16 * 1600,
    "fits 3 L4s, not 2 (24 x 4,500)": 24 * 4500,
    "RAG (64 x 4,000)": 64 * 4000,
    "agents (256 x 2,000)": 256 * 2000,
}
OUT["working_sets"] = configs
fig, ax = plt.subplots(figsize=(6.0, 3.0))
names = list(GPUS)
budgets = [kv_budget_tokens(GPUS[g][1]) / 1000 for g in names]
ax.barh(names, budgets, color="#9ecae1", label="KV budget per replica", zorder=1)
colors = ["#31a354", "#756bb1", "#e6550d", "#de2d26"]
styles = ["--", (0, (5, 1, 1, 1)), "-.", ":"]
for (lbl, ws), c, st in zip(configs.items(), colors, styles):
    ax.axvline(ws / 1000, color=c, ls=st, lw=1.8, label=f"working set: {lbl}", zorder=3)
ax.set_xscale("log")
ax.set_xlim(10, 1000)
ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}K"))
ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
ax.set_xlabel("tokens (log scale)")
ax.set_title("Prompt working set vs per-replica KV-cache budget")
ax.legend(frameon=False, fontsize=7, loc="upper left", bbox_to_anchor=(1.01, 1.0))
fig.savefig(FIG / "d2_kv_budget.pdf")
plt.close(fig)

# ---- 3. how much hot traffic a scale-in can destroy -----------------------
rng = np.random.default_rng(297)


def zipf_weights(groups: int, s: float) -> np.ndarray:
    w = 1.0 / np.arange(1, groups + 1) ** s
    return w / w.sum()


def lost_share(groups: int, s: float, replicas: int, trials: int = 20000):
    """Share of request traffic whose cached prefix lives on the removed replica.

    default     : the ReplicaSet removes a replica uniformly at random
                  (equal-age pods; Kubernetes' tie-break is effectively arbitrary)
    cache-aware : removes the replica that carries the least cached traffic
                  (its hit rate and usage are lowest, so its cost is lowest)
    """
    w = zipf_weights(groups, s)
    assign = rng.integers(0, replicas, size=(trials, groups))
    load = np.zeros((trials, replicas))
    for r in range(replicas):
        load[:, r] = (w * (assign == r)).sum(axis=1)
    default = load.mean(axis=1)              # expectation over a uniform pick
    aware = load.min(axis=1)
    worst = load.max(axis=1)
    return float(default.mean()), float(aware.mean()), float(worst.mean())


svals = [0.0, 0.5, 1.0, 1.5, 2.0]
OUT["lost_share_vs_zipf"] = {}
for G in (16, 64):
    OUT["lost_share_vs_zipf"][G] = {s: lost_share(G, s, 3) for s in svals}
OUT["lost_share_vs_replicas"] = {N: lost_share(16, 1.0, N) for N in (2, 3, 4, 6, 8, 10)}

fig, axes = plt.subplots(1, 2, figsize=(8.5, 3.3))
ax = axes[0]
for G, ls in ((16, "-"), (64, "--")):
    d = OUT["lost_share_vs_zipf"][G]
    ax.plot(svals, [d[s][0] for s in svals], ls, color="#de2d26", marker="o", ms=3, label=f"default, G={G}")
    ax.plot(svals, [d[s][1] for s in svals], ls, color="#3182bd", marker="o", ms=3, label=f"ideal selector, G={G}")
ax.set_xlabel("Zipf exponent s (traffic skew)")
ax.set_ylabel("share of traffic that loses its cache")
ax.set_title("N = 3 replicas")
ax.legend(frameon=False, fontsize=7)
ax = axes[1]
Ns = list(OUT["lost_share_vs_replicas"])
ax.plot(Ns, [OUT["lost_share_vs_replicas"][n][0] for n in Ns], color="#de2d26", marker="o", ms=3, label="default")
ax.plot(Ns, [OUT["lost_share_vs_replicas"][n][1] for n in Ns], color="#3182bd", marker="o", ms=3, label="ideal selector")
ax.set_xlabel("replicas before scale-in (N)")
ax.set_title("G = 16 groups, s = 1.0")
ax.legend(frameon=False, fontsize=8)
fig.tight_layout()
fig.savefig(FIG / "d2_lost_share.pdf")
plt.close(fig)

# ---- 4. one-time re-prefill bill after scale-in ---------------------------
# With enough KV headroom, each lost group is recomputed once and then cached
# again, so the total extra GPU time is (groups lost) * prefill(L).
def reprefill_gpu_seconds(groups, replicas, L, gpu):
    return groups / replicas * prefill_seconds(L, GPUS[gpu][0])


OUT["reprefill_examples"] = {
    "modal_like_A100": reprefill_gpu_seconds(16, 3, 1600, "A100-80GB"),
    "fits3_not2_L4": reprefill_gpu_seconds(24, 3, 4500, "L4"),
    "rag_L4": reprefill_gpu_seconds(64, 3, 4000, "L4"),
    "agents_L4": reprefill_gpu_seconds(256, 3, 2000, "L4"),
}

(DATA / "cost_model.json").write_text(json.dumps(OUT, indent=2, default=float))

# ---- LaTeX tables ------------------------------------------------------------
rows = []
for g, (f, m) in GPUS.items():
    p = OUT["prefill_seconds"][g]
    rows.append(f"{g} & {f/1e12:.0f} & {m} & {p[1600]*1000:.0f} & {p[4096]*1000:.0f} & "
                f"{p[8192]*1000:.0f} & {OUT['kv_budget_tokens'][g]/1000:,.0f}K \\\\")
t1 = "\n".join(rows)
rows = []
for s in svals:
    d16, d64 = OUT["lost_share_vs_zipf"][16][s], OUT["lost_share_vs_zipf"][64][s]
    rows.append(f"{s:.1f} & {d16[0]*100:.1f} & {d16[1]*100:.1f} & {d16[2]*100:.1f} & "
                f"{d64[0]*100:.1f} & {d64[1]*100:.1f} \\\\")
t2 = "\n".join(rows)
(DATA / "cost_model_tables.tex").write_text(
    "% generated by scripts/cost_model.py; do not edit by hand\n"
    "\\newcommand{\\TabPrefillRows}{" + t1 + "}\n"
    "\\newcommand{\\TabLostRows}{" + t2 + "}\n")

print(json.dumps({k: OUT[k] for k in ("kv_bytes_per_token", "kv_budget_tokens", "reprefill_examples")}, indent=1))
print("prefill ms @1600:", {g: round(v[1600] * 1000, 1) for g, v in OUT["prefill_seconds"].items()})
print("lost share G=16:", {s: tuple(round(x, 3) for x in v) for s, v in OUT["lost_share_vs_zipf"][16].items()})
print("lost share vs N:", {n: tuple(round(x, 3) for x in v) for n, v in OUT["lost_share_vs_replicas"].items()})
