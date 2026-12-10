"""Broker 1 (Step 4) — Live Polling + Batch Cost Allocation + Live Federation Dispatch & Verification."""

from __future__ import annotations

import copy
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inferentienet.cost_tool import allocate_batch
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

# Initial pending overflow queue (Q) waiting inside uitvoering's Column
INITIAL_OVERFLOW_Q = {
    "uitvoering": [
        {
            "workload_id": "Q-01", "org": "uitvoering", "data_class": "bijzonder",
            "tier": "interactief", "task": "chat", "ref_gpu_sec": 12.0,
            "prompt": "Fiscaal dossier (mag kolom niet verlaten).", "max_tokens": 400,
        },
        {
            "workload_id": "Q-02", "org": "uitvoering", "data_class": "vertrouwelijk",
            "tier": "interactief", "task": "chat", "ref_gpu_sec": 18.0,
            "prompt": "Vat dit vertrouwelijke bezwaarschrift samen. " * 150, "max_tokens": 800,
        },
        {
            "workload_id": "Q-03", "org": "uitvoering", "data_class": "intern",
            "tier": "batch", "task": "classificeren", "ref_gpu_sec": 45.0,
            "prompt": "Classificeer deze beleidsdocumenten. " * 150, "max_tokens": 400,
        },
        {
            "workload_id": "Q-04", "org": "uitvoering", "data_class": "vertrouwelijk",
            "tier": "kritiek", "task": "chat", "ref_gpu_sec": 20.0,
            "use_case": "handhaving-chat",
            "prompt": "Spoedmelding tijdens handhavingsactie. " * 150, "max_tokens": 600,
        },
        {
            "workload_id": "Q-05", "org": "uitvoering", "data_class": "UNKNOWN",
            "tier": "interactief", "task": "chat", "ref_gpu_sec": 10.0,
            "prompt": "Onbekend label.", "max_tokens": 200,
        },
    ],
}


def tag(value: str | None, table: dict[str, str]) -> str:
    if not value:
        return "none"
    gloss = table.get(value)
    return f"{value} ({gloss})" if gloss else f"{value} (unrecognized)"


def poll_federation_status(world: World, host: str = "127.0.0.1", timeout: float = 1.5) -> tuple[dict, dict]:
    """Read live capacity and load from GET /federation/v1/status on every gateway."""
    org_view, site_loads = {}, {}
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


def dispatch_to_peer(job: dict, allocation: dict, org_view: dict, cycle: int, timeout: float = 3.0) -> dict:
    """Try ranked federation peers in order via POST /federation/v1/chat/completions."""
    attempts = []
    decision_id = f"B1-c{cycle}-{job['workload_id']}"

    for rank, cand in enumerate(allocation["ranked_candidates"], start=1):
        target_org = cand["owner_org"]
        target_site = cand["site_id"]
        peer_url = org_view[target_org]["url"]

        headers = {
            "X-Origin-Org": job["org"],
            "X-Target-Site": target_site,
            "X-Data-Class": job["data_class"],
            "X-Tier": allocation["tier"],
            "X-Task": job["task"],
            "X-Decision-Id": decision_id,
        }
        payload = {
            "model": cand["model"],
            "messages": [{"role": "user", "content": job.get("prompt", "Gesimuleerde taak.")}],
            "max_tokens": int(job.get("max_tokens", 400)),
        }

        try:
            status, body, _ = request_json(
                f"{peer_url}/federation/v1/chat/completions",
                payload=payload,
                headers=headers,
                timeout=timeout,
            )
        except OSError as exc:
            attempts.append({"rank": rank, "site_id": target_site, "http_status": 503, "error": str(exc)})
            continue

        if status == 200 and isinstance(body, dict):
            # Immediately verify the receiver's live external_load_s updated
            _, post_st, _ = request_json(f"{peer_url}/federation/v1/status", timeout=timeout)
            receiver_site = (post_st or {}).get("sites", {}).get(target_site, {})
            return {
                "dispatch_status": "DISPATCHED",
                "decision_id": decision_id,
                "executed_at_site": target_site,
                "executed_by_org": target_org,
                "model": body.get("model"),
                "simulated": bool(body.get("simulated", True)),
                "usage": body.get("usage", {}),
                "reply_preview": body["choices"][0]["message"]["content"],
                "estimated_charge_eur": cand["estimated_charge_eur"],
                "receiver_external_load_after_s": receiver_site.get("external_load_s"),
                "receiver_utilisation_after": receiver_site.get("utilisation"),
                "attempts": attempts + [{"rank": rank, "site_id": target_site, "http_status": 200}],
            }

        err_msg = (body or {}).get("error", {}).get("message", f"HTTP {status}")
        attempts.append({"rank": rank, "site_id": target_site, "http_status": status, "error": err_msg})

    return {
        "dispatch_status": "ALL_CANDIDATES_REFUSED",
        "decision_id": decision_id,
        "executed_at_site": None,
        "attempts": attempts,
    }

def run_broker1_cycle(cycle: int, world: World, pending_queues: dict[str, list[dict]], hour: float = 10.0) -> dict:
    """Run one full Broker 1 cycle. Returns clean JSON-ready dict (UI-compatible)."""
    org_view, site_loads = poll_federation_status(world)

    live_loads = {
        org: {
            sid: {"util": st["utilisation"], "ext_s": st["external_load_s"]}
            for sid, st in info["sites"].items()
        } if info["online"] else "OFFLINE"
        for org, info in org_view.items()
    }

    queue_snapshot_before = {
        org: [f"{j['workload_id']}({j['tier']}/{j['data_class']})" for j in q]
        for org, q in pending_queues.items()
    }

    overflowing = []
    for org_id, info in org_view.items():
        if not info["online"] or not pending_queues.get(org_id):
            continue
        for sid, st in info["sites"].items():
            util = float(st.get("utilisation") or 0.0)
            if util >= OVERFLOW_TRIGGER_UTIL:
                overflowing.append({"org": org_id, "site_id": sid, "utilisation": util})

    if not overflowing:
        return {
            "cycle": cycle,
            "broker_state": "IDLE",
            "triggered_by": [],
            "live_loads": live_loads,
            "queue_before": queue_snapshot_before,
            "processing_order": [],
            "results": [],
            "cost_summary": {"total_eur": 0.0, "total_tokens": 0, "by_route": {}},
            "queue_after": queue_snapshot_before,
        }

    results = []
    processing_order = []
    cost_by_route: dict[str, dict] = {}
    total_eur = 0.0
    total_tokens = 0

    for ov in overflowing:
        org_id = ov["org"]
        jobs = list(pending_queues[org_id])
        job_by_id = {j["workload_id"]: j for j in jobs}

        plan = allocate_batch(jobs, site_loads, hour=hour, world=world)
        processing_order.extend(plan["processing_order"])
        still_pending = []

        for alloc in plan["allocations"]:
            job = job_by_id[alloc["workload_id"]]
            if alloc["status"] == "RANKED":
                disp = dispatch_to_peer(job, alloc, org_view, cycle)
                results.append({"allocation": alloc, "dispatch": disp})
                if disp["dispatch_status"] == "DISPATCHED":
                    eur = float(disp["estimated_charge_eur"])
                    tok = int(disp["usage"].get("total_tokens", 0))
                    total_eur += eur
                    total_tokens += tok
                    route_key = f"{org_id} -> {disp['executed_by_org']} ({disp['executed_at_site']})"
                    entry = cost_by_route.setdefault(route_key, {"jobs": 0, "tokens": 0, "eur": 0.0})
                    entry["jobs"] += 1
                    entry["tokens"] += tok
                    entry["eur"] = round(entry["eur"] + eur, 6)
                else:
                    still_pending.append(job)
            else:
                results.append({
                    "allocation": alloc,
                    "dispatch": {"dispatch_status": "NOT_DISPATCHED", "reason": alloc["reason"]},
                })
                if alloc["status"] == "NO_ELIGIBLE_FEDERATION_PEER":
                    still_pending.append(job)

        pending_queues[org_id] = still_pending

    queue_snapshot_after = {
        org: [f"{j['workload_id']}({j['tier']}/{j['data_class']})" for j in q]
        for org, q in pending_queues.items()
    }

    return {
        "cycle": cycle,
        "broker_state": "AWAKE",
        "triggered_by": overflowing,
        "live_loads": live_loads,
        "queue_before": queue_snapshot_before,
        "processing_order": processing_order,
        "results": results,
        "cost_summary": {
            "total_eur": round(total_eur, 6),
            "total_tokens": total_tokens,
            "by_route": cost_by_route,
        },
        "queue_after": queue_snapshot_after,
    }


def print_cycle_report(rep: dict) -> None:
    print(f"\n================ Cycle #{rep['cycle']} | Broker 1: {rep['broker_state']} ================")
    print("Live federation gateway loads (I):")
    for org, sites in rep["live_loads"].items():
        if sites == "OFFLINE":
            print(f"  - {tag(org, ORG_LABELS):32} | OFFLINE")
        else:
            s = ", ".join(f"{sid}: {v['util']:.0%} busy (ext={v['ext_s']:.1f}s)" for sid, v in sites.items())
            print(f"  - {tag(org, ORG_LABELS):32} | {s}")

    if rep["broker_state"] == "IDLE":
        print(f"Queue (Q) waiting : {rep['queue_before']}")
        return

    triggers = ", ".join(f"{tag(t['org'], ORG_LABELS)} [{t['site_id']} at {t['utilisation']:.0%}]" for t in rep["triggered_by"])
    print(f"Overflow trigger  : {triggers}")
    print(f"Queue BEFORE (Q)  : {rep['queue_before']}")
    print(f"Priority order    : {rep['processing_order']}  (P1=kritiek -> P2=interactief -> P3=batch)")

    print("\nDecisions & Costs:")
    for item in rep["results"]:
        a, d = item["allocation"], item["dispatch"]
        top_score = a["ranked_candidates"][0]["total_score"] if a["ranked_candidates"] else "-"
        if d["dispatch_status"] == "DISPATCHED":
            print(
                f"  [{a['workload_id']}] {a['tier']:11} | {a['data_class']:13} | "
                f"DISPATCHED -> {d['executed_at_site']} ({d['model']}) | "
                f"score={top_score} | cost=EUR {d['estimated_charge_eur']:.4f} | "
                f"tokens={d['usage'].get('total_tokens')} | ext_load_after={d['receiver_external_load_after_s']}s"
            )
        else:
            print(
                f"  [{a['workload_id']}] {a['tier']:11} | {a['data_class']:13} | "
                f"{a['status']} | cost=EUR 0.0000 | why: {a['reason']}"
            )

    cs = rep["cost_summary"]
    print("\nCycle Cost Summary (Settlement):")
    print(f"  Total dispatched cost : EUR {cs['total_eur']:.4f} ({cs['total_tokens']} tokens)")
    for route, vals in cs["by_route"].items():
        print(f"  - {route:36} | jobs={vals['jobs']} | tokens={vals['tokens']} | EUR {vals['eur']:.4f}")

    print(f"Queue AFTER (Q)   : {rep['queue_after']}")

if __name__ == "__main__":
    world = load_world()
    queues = copy.deepcopy(INITIAL_OVERFLOW_Q)
    print("Broker 1 (Step 4 — Full Live Dispatch Loop) started. Ctrl+C to stop.")
    cycle = 1
    try:
        while True:
            print_cycle_report(run_broker1_cycle(cycle, world, queues))
            cycle += 1
            time.sleep(CYCLE_SECONDS)
    except KeyboardInterrupt:
        print("\nBroker 1 stopped.")