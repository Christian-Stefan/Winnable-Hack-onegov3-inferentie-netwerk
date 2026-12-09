import json
import time
import urllib.error
import urllib.request

# The 4 federation gateways (adjust ports if your terminal shows different ones)
GATEWAYS = {
    "ministerie": "http://localhost:8101",
    "uitvoering": "http://localhost:8102",
    "provincie":  "http://localhost:8103",
    "gemeenten":  "http://localhost:8104",
}

# Candidate read-only endpoints to check on each mock gateway
STATUS_PATHS = ["/status", "/health", "/admin/load", "/metrics", "/"]
CYCLE_SECONDS = 30  # Set to 900 later for 15-minute cycles; 10s is faster for testing

def fetch_json(url: str, timeout: float = 2.0):
    """Send a GET request and return (status_code, parsed_body_or_text)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:
        return None, str(e)


def poll_gateway(org: str, base_url: str) -> dict:
    """Ask one institution's gateway for its current state (I in your diagram)."""
    for path in STATUS_PATHS:
        code, data = fetch_json(base_url + path)
        if code == 200:
            return {"org": org, "online": True, "endpoint": path, "data": data}
    return {"org": org, "online": False, "endpoint": None, "data": "No 200 response on probed paths"}


def run_cycle(cycle_num: int):
    print(f"\n=== Broker 1 | Poll Cycle #{cycle_num} ===")
    snapshot = {}
    for org, url in GATEWAYS.items():
        info = poll_gateway(org, url)
        snapshot[org] = info
        status = f"ONLINE ({info['endpoint']})" if info["online"] else "OFFLINE / NO STATUS PATH"
        print(f"  {org:12} | {url} | {status}")
        if info["online"]:
            print(f"               data: {info['data']}")
    return snapshot


if __name__ == "__main__":
    print(f"Starting Broker 1 live poller (cycle = {CYCLE_SECONDS}s). Press Ctrl+C to stop.")
    cycle = 1
    try:
        while True:
            run_cycle(cycle)
            cycle += 1
            time.sleep(CYCLE_SECONDS)
    except KeyboardInterrupt:
        print("\nBroker 1 stopped.")