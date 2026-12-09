"""Broker 1 (Step 2) — Pure Intra-Federation Overflow Detection & Eligibility Filter."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inferentienet.httpjson import request_json
from inferentienet.model import World, load_world

CYCLE_SECONDS = 5
OVERFLOW_TRIGGER_UTIL = 0.85

# Official repo keys -> human-readable English glosses (display only)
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
VERDICT_LABELS = {
    "FEDERATION_CANDIDATES_FOUND": "PASSED BROKER 1 (eligible federation peer sites found)",
    "REJECT_TO_COLUMN":            "BLOCKED BY LAW (must stay inside own organisation)",
    "NO_FEDERATION_CAPACITY":      "NO PEER AVAILABLE (no federation site can take this job right now)",
}

SAMPLE_OVERFLOW_Q = {
    "uitvoering": [
        {"workload_id": "Q-01", "org": "uitvoering", "data_class": "bijzonder",     "tier": "interactief", "task": "chat",    "ref_gpu_sec": 12.0},
        {"workload_id": "Q-02", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "interactief", "task": "chat",    "ref_gpu_sec": 18.0},
        {"workload_id": "Q-03", "org": "uitvoering", "data_class": "intern",        "tier": "batch",       "task": "analyse", "ref_gpu_sec": 45.0},
        {"workload_id": "Q-04", "org": "uitvoering", "data_class": "vertrouwelijk", "tier": "kritiek",     "task": "analyse", "ref_gpu_sec": 25.0},
        {"workload_id": "Q-05", "org": "uitvoering", "data_class": "UNKNOWN",       "tier": "interactief", "task": "chat",    "ref_gpu_sec": 10.0},
    ],
    "gemeenten": [
        {"workload_id": "Q-06", "org": "gemeenten",  "data_class": "vertrouwelijk", "tier": "interactief", "task": "chat",    "ref_gpu_sec": 15.0},
    ],
}


def tag(value: str | None, table: dict[str, str]) -> str:
    if not value:
        return "none"
    gloss = table.get(value)
    return f"{value} ({gloss})" if gloss else f"{value} (unrecognized)"


def poll_federation_status(world: World, host: str = "127.0.0.1", timeout: float = 1.5) -> dict:
    snapshot = {}
    for org_id, org in world.network.organisations.items():
        url = f"http://{host}:{org.gateway_port}"
        try:
            code, body, _ = request_json(f"{url}/federation/v1/status", timeout=timeout)
            if code == 200 and isinstance(body, dict):
                snapshot[org_id] = {"online": True, "url": url, "sites": body.get("sites", {})}
                continue
        except OSError:
            pass
        snapshot[org_id] = {"online": False, "url": url, "sites": {}}
    return snapshot


def resolve_model_class(task: str, world: World) -> str | None:
    for rule in world.policy.task_models:
        if rule.task == task:
            return rule.model_class
    return None


def filter_federation_peers(job: dict, fed_status: dict, world: World) -> dict:
    dc_id = job.get("data_class")
    tier_id = job.get("tier")
    org_id = job["org"]
    work_s = float(job["ref_gpu_sec"])
    base = {
        "workload_id": job["workload_id"],
        "org": org_id,
        "data_class": dc_id,
        "tier": tier_id,
        "task": job["task"],
        "ref_gpu_sec": work_s,
    }

    # Fail closed on missing or unrecognized data_class
    if dc_id not in world.policy.data_classes:
        return base | {
            "verdict": "REJECT_TO_COLUMN",
            "model_class": None,
            "eligible_peers": [],
            "excluded": [{"site": "*", "owner": "*", "reason": f"Fail-closed: unknown data_class {dc_id!r}"}],
        }

    dc = world.policy.data_classes[dc_id]
    tier = world.policy.tiers[tier_id]
    model_class = resolve_model_class(job["task"], world)

    # Hard boundary: data may not leave its own Column
    if "federatie" not in dc.allowed_relations:
        return base | {
            "verdict": "REJECT_TO_COLUMN",
            "model_class": model_class,
            "eligible_peers": [],
            "excluded": [{"site": "*", "owner": "*", "reason": f"Legal block: '{dc_id}' cannot leave own Column"}],
        }

    max_util = world.policy.coordination.max_utilisation
    eligible, excluded = [], []

    for site in world.network.sites.values():
        if world.network.relation(org_id, site) != "federatie":
            continue

        peer = fed_status.get(site.owner, {})
        if not peer.get("online") or site.id not in peer["sites"]:
            excluded.append({"site": site.id, "owner": site.owner, "reason": "peer gateway is offline"})
            continue

        st = peer["sites"][site.id]
        cap, load, ext = float(st["capacity_s"]), float(st["load_s"]), float(st["external_load_s"])

        if dc_id not in site.accepts_data_classes or tier_id not in site.accepts_tiers:
            excluded.append({"site": site.id, "owner": site.owner, "reason": "site does not accept this data_class or tier"})
            continue

        model = world.network.model_for(site, model_class) if model_class else None
        if model is None:
            excluded.append({"site": site.id, "owner": site.owner, "reason": f"does not host required model class '{model_class}'"})
            continue

        util_after = (load + work_s) / cap if cap > 0 else 1.0
        ext_share_after = (ext + work_s) / cap if cap > 0 else 1.0
        in_solidarity_reserve = (
            tier.receiving_reserve_share > 0
            and ext_share_after <= tier.receiving_reserve_share
            and util_after <= 1.0
        )
        if not in_solidarity_reserve and (util_after > max_util or ext_share_after > site.max_external_share):
            excluded.append({
                "site": site.id,
                "owner": site.owner,
                "reason": f"receiving protection cap hit (load would reach {util_after:.0%}, cap {max_util:.0%})",
            })
            continue

        eligible.append({
            "org": site.owner,
            "site_id": site.id,
            "gateway_url": peer["url"],
            "model": model.id,
            "utilisation": st["utilisation"],
            "util_after": round(util_after, 4),
            "tariff_eur_per_gpu_hour": site.tariff_eur_per_gpu_hour,
            "solidarity_reserve_used": in_solidarity_reserve and util_after > max_util,
        })

    verdict = "FEDERATION_CANDIDATES_FOUND" if eligible else "NO_FEDERATION_CAPACITY"
    return base | {
        "model_class": model_class,
        "verdict": verdict,
        "eligible_peers": eligible,
        "excluded": excluded,
    }


def run_broker1_cycle(cycle: int, world: World) -> dict:
    fed_status = poll_federation_status(world)

    overflowing = []
    for org_id, info in fed_status.items():
        if not info["online"]:
            continue
        for sid, st in info["sites"].items():
            util = st.get("utilisation") or 0.0
            if util >= OVERFLOW_TRIGGER_UTIL and SAMPLE_OVERFLOW_Q.get(org_id):
                overflowing.append({"org": org_id, "site_id": sid, "utilisation": util})

    live_loads = {
        org: {sid: st["utilisation"] for sid, st in info["sites"].items()} if info["online"] else "OFFLINE"
        for org, info in fed_status.items()
    }
    if not overflowing:
        return {"cycle": cycle, "broker_state": "IDLE", "triggered_by": [], "live_loads": live_loads, "decisions": []}

    decisions = [
        filter_federation_peers(job, fed_status, world)
        for ov in overflowing
        for job in SAMPLE_OVERFLOW_Q[ov["org"]]
    ]
    return {"cycle": cycle, "broker_state": "AWAKE", "triggered_by": overflowing, "live_loads": live_loads, "decisions": decisions}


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
        print("Status: All institutions below overflow threshold. Broker 1 stays asleep.")
        return

    triggers = ", ".join(f"{tag(t['org'], ORG_LABELS)} [{t['site_id']} at {t['utilisation']:.0%}]" for t in rep["triggered_by"])
    print(f"Overflow trigger (Q) detected at: {triggers}")

    for d in rep["decisions"]:
        print(f"\n  [{d['workload_id']}] From: {tag(d['org'], ORG_LABELS)} | Work: {d['ref_gpu_sec']} ref GPU-s")
        print(f"    Request : data_class={tag(d['data_class'], DATA_CLASS_LABELS)} | tier={tag(d['tier'], TIER_LABELS)}")
        print(f"    Task    : {tag(d['task'], TASK_LABELS)} -> requires model_class={tag(d['model_class'], MODEL_CLASS_LABELS)}")
        print(f"    Verdict : {d['verdict']} ({VERDICT_LABELS[d['verdict']]})")

        if d["eligible_peers"]:
            print("    Eligible federation peer sites:")
            for p in d["eligible_peers"]:
                reserve = " [USES KRITIEK SOLIDARITY RESERVE]" if p["solidarity_reserve_used"] else ""
                print(
                    f"      + {p['site_id']} (owner: {tag(p['org'], ORG_LABELS)} | "
                    f"current load: {p['utilisation']:.0%} -> after job: {p['util_after']:.0%} | "
                    f"model: {p['model']} | tariff: EUR {p['tariff_eur_per_gpu_hour']:.2f}/GPU-h){reserve}"
                )
        else:
            print("    Eligible federation peer sites: NONE")

        if d["excluded"]:
            print("    Excluded federation sites:")
            for ex in d["excluded"]:
                owner = f" [{tag(ex['owner'], ORG_LABELS)}]" if ex["owner"] != "*" else ""
                print(f"      - {ex['site']}{owner}: {ex['reason']}")


if __name__ == "__main__":
    world = load_world()
    print(f"Broker 1 (Step 2) started | max_utilisation={world.policy.coordination.max_utilisation:.0%} | Ctrl+C to stop.")
    cycle = 1
    try:
        while True:
            print_cycle_report(run_broker1_cycle(cycle, world))
            cycle += 1
            time.sleep(CYCLE_SECONDS)
    except KeyboardInterrupt:
        print("\nBroker 1 stopped.")