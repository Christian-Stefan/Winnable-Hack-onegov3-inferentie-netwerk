"""Broker 1 (Step 3) — Live Gateway Poller calling the external cost_tool (routing.py)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inferentienet.cost_tool import evaluate_task_costs
from inferentienet.httpjson import request_json
from inferentienet.model import World, load_world

CYCLE_SECONDS = 5
OVERFLOW_TRIGGER_UTIL = 0.85

# Official keys -> English display glosses
ORG_LABELS = {
    "ministerie": "Ministry",
    "uitvoering": "Executive Agency",
    "provincie":  "Province",
    "gemeenten":  "Municipalities",
}
DATA_CLASS_LABELS = {
    "openbaar":      "public — federation allowed",
    "intern":        "internal — federation allowed",
    "vertrouwelijk": "confidential — federation allowed",
    "bijzonder":     "special — own Column only",
}
TIER_LABELS = {
    "kritiek":     "critical / emergency",
    "interactief": "interactive / live user",
    "batch":       "batch / background",
}
TASK_LABELS = {
    "zoeken":        "search",
    "classificeren": "classify",
    "samenvatten":   "summarize",
    "chat":          "chat",
    "vertalen":      "translate",
    "analyse":       "analysis",
}
MODEL_CLASS_LABELS = {
    "embedding": "embedding",
    "klein":     "small",
    "middel":    "medium",
    "groot":     "large",
}
STATUS_LABELS = {
    "RANKED":                     "ROUTING DECISION A(i) READY (ranked by cost_tool)",
    "BLOCKED_TO_COLUMN":          "BLOCKED BY LAW (must stay in own Column)",
    "NO_ELIGIBLE_FEDERATION_PEER": "NO FEDERATION PEER AVAILABLE (no site hosts model or all above cap)",
}

# Sample overflow jobs (Q) covering: legal block, 2-peer race, 3-peer race, large model, fail-closed
SAMPLE_OVERFLOW_Q = {
    "uitvoering": [
        {"workload_id": "Q-01", "org": "uitvoering", "data_class": "bijzonder",     "tier": "interactief", "task": "chat",          "ref_gpu_sec": 12.0},
        {"workload_id": "Q-02", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "interactief", "task": "chat",          "ref_gpu_sec": 18.0},
        {"workload_id": "Q-03", "org": "uitvoering", "data_class": "intern",        "tier": "batch",       "task": "classificeren", "ref_gpu_sec": 45.0},
        {"workload_id": "Q-04", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "kritiek",     "task": "analyse",       "ref_gpu_sec": 25.0, "use_case": "handhaving-analyse"},
        {"workload_id": "Q-05", "org": "uitvoering", "data_class": "UNKNOWN",       "tier": "interactief", "task": "chat",          "ref_gpu_sec": 10.0},
    ],
    "gemeenten": [
        {"workload_id": "Q-06", "org": "gemeenten",  "data_class": "vertrouwelijk", "tier": "interactief", "task": "chat",          "ref_gpu_sec": 15.0},
    ],
}


def tag(value: str | None, table: dict[str, str]) -> str:
    if not value:
        return "none"
    gloss = table.get(value)
    return f"{value} ({gloss})" if gloss else f"{value} (unrecognized)"


def poll_federation_status(world: World, host: str = "127.0.0.1", timeout: float = 1.5) -> tuple[dict, dict]:
    """Poll /federation/v1/status on all 4 gateways.
    Returns (org_view, flat_site_loads_for_cost_tool).
    """
    org_view = {}
    site_loads = {}

    for org_id, org in world.network.organisations.items():
        url = f"http://{host}:{org.gateway_port}"
        try:
            code, body, _ = request_json(f"{url}/federation/v1/status", timeout=timeout)
            if code == 200 and isinstance(body, dict):
                sites = body.get("sites", {})
                org_view[org_id] = {"online": True, "url": url, "sites": sites}
                for sid, st in sites.items():
                    site_loads[sid] = {
                        "utilisation": float(st.get("utilisation") or 0.0),
                        "external_load_s": float(st.get("external_load_s") or 0.0),
                        "accepting": True,
                    }
                continue
        except OSError:
            pass

        org_view[org_id] = {"online": False, "url": url, "sites": {}}
        for site in world.network.sites.values():
            if site.owner == org_id:
                site_loads[site.id] = {"utilisation": 1.0, "external_load_s": 0.0, "accepting": False}

    return org_view, site_loads


def run_broker1_cycle(cycle: int, world: World, hour: float = 10.0) -> dict:
    org_view, site_loads = poll_federation_status(world)

    overflowing = []
    for org_id, info in org_view.items():
        if not info["online"]:
            continue
        for sid, st in info["sites"].items():
            util = float(st.get("utilisation") or 0.0)
            if util >= OVERFLOW_TRIGGER_UTIL and SAMPLE_OVERFLOW_Q.get(org_id):
                overflowing.append({"org": org_id, "site_id": sid, "utilisation": util})

    live_loads = {
        org: {sid: st["utilisation"] for sid, st in info["sites"].items()} if info["online"] else "OFFLINE"
        for org, info in org_view.items()
    }
    if not overflowing:
        return {"cycle": cycle, "broker_state": "IDLE", "triggered_by": [], "live_loads": live_loads, "decisions": []}

    decisions = [
        evaluate_task_costs(job, site_loads, hour=hour, world=world)
        for ov in overflowing
        for job in SAMPLE_OVERFLOW_Q[ov["org"]]
    ]
    return {
        "cycle": cycle,
        "broker_state": "AWAKE",
        "triggered_by": overflowing,
        "live_loads": live_loads,
        "decisions": decisions,
    }


def print_cycle_report(rep: dict) -> None:
    print(f"\n================ Cycle #{rep['cycle']} | Broker 1: {rep['broker_state']} ================")
    print("Live federation gateway loads (I):")
    for org, sites in rep["live_loads"].items():
        if sites == "OFFLINE":
            print(f"  - {tag(org, ORG_LABELS):32} | OFFLINE")
        else:
            load_str = ", ".join(f"{sid}: {u:.0%} busy" for sid, u in sites.items())
            print(f"  - {tag(org, ORG_LABELS):32} | {load_str}")

    if rep["broker_state"] == "IDLE":
        print("Status: All institutions below overflow threshold (85%). Broker 1 stays asleep.")
        return

    triggers = ", ".join(f"{tag(t['org'], ORG_LABELS)} [{t['site_id']} at {t['utilisation']:.0%}]" for t in rep["triggered_by"])
    print(f"Overflow trigger (Q) detected at: {triggers}")

    for d in rep["decisions"]:
        print(f"\n  [{d['workload_id']}] From: {tag(d['org'], ORG_LABELS)} | Work: {d['work_ref_gpu_s']} ref GPU-s")
        print(f"    Request : data_class={tag(d['data_class'], DATA_CLASS_LABELS)} | tier={tag(d['tier'], TIER_LABELS)}")
        print(f"    Task    : {tag(d['task'], TASK_LABELS)} -> model_class={tag(d['model_class'], MODEL_CLASS_LABELS)}")
        print(f"    Status  : {d['status']} ({STATUS_LABELS[d['status']]})")
        print(f"    Decision: {d['reason']}")

        if d["ranked_candidates"]:
            print("    Ranked federation peers (lower total_score wins):")
            for rank, c in enumerate(d["ranked_candidates"], start=1):
                b = c["score_breakdown"]
                marker = "WINNER ->" if rank == 1 else f"#{rank} backup"
                reserve = " [SOLIDARITY RESERVE]" if c["used_critical_reserve"] else ""
                print(
                    f"      {marker:9} {c['site_id']} (owner: {tag(c['owner_org'], ORG_LABELS)} | model: {c['model']}){reserve}\n"
                    f"                total_score={c['total_score']} "
                    f"[time={b['time']}, load={b['load']}, money={b['money']}, sovereignty={b['sovereignty']}]\n"
                    f"                load: {c['current_util']:.0%} -> {c['util_after']:.0%} | "
                    f"est. settlement charge: EUR {c['estimated_charge_eur']:.4f}"
                )


if __name__ == "__main__":
    world = load_world()
    print("Broker 1 (Step 3 — External cost_tool Integration) started. Ctrl+C to stop.")
    cycle = 1
    try:
        while True:
            print_cycle_report(run_broker1_cycle(cycle, world))
            cycle += 1
            time.sleep(CYCLE_SECONDS)
    except KeyboardInterrupt:
        print("\nBroker 1 stopped.")