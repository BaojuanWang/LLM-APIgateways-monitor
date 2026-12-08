"""Read a completed regular batch independently of weekly rechecks and CSV rotation."""
import csv
import io
import json
from collections import deque
from datetime import datetime, timedelta

from domain_utils import is_valid_host


def history_paths(results):
    legacy = results / "monitor_results.csv"
    return ([legacy] if legacy.is_file() else []) + sorted((results / "history").glob("monitor_results_*.csv"))


def roster(results):
    domains = set()
    for name in ("hvoy_latest.csv", "manual_sites.csv", "master_sites.csv"):
        path = results.parent / "data" / name
        if path.exists():
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    domain = row["domain"].strip().lower().split("://")[-1].split("/")[0].split("?")[0]
                    if is_valid_host(domain):
                        domains.add(domain)
    return domains


def latest_batch(results, extra_domains=()):
    """New runs publish exact byte spans. Older snapshots require a roster-verified suffix."""
    manifest = results / "latest_monitor_batch.json"
    if manifest.exists():
        info = json.loads(manifest.read_text())
        rows = []
        for part in info["parts"]:
            with (results / "history" / part["file"]).open("rb") as stream:
                header = stream.readline()
                stream.seek(part["start"])
                payload = stream.read(part["end"] - part["start"])
                if len(payload) != part["end"] - part["start"] or not payload.endswith(b"\n"):
                    raise ValueError("Incomplete regular batch span")
                rows.extend(csv.DictReader(io.StringIO((header + payload).decode("utf-8-sig"), newline="")))
        if not rows or len(rows) != info["count"] or len({r["domain"] for r in rows}) != len(rows):
            raise ValueError("Incomplete regular batch manifest")
        return rows

    expected = roster(results) | set(extra_domains)
    if not expected:
        raise ValueError("No monitor roster to verify the historical batch")
    tail = deque(maxlen=len(expected) + 1)
    # Read only the necessary trailing files, including a previous shard at a rotation.
    for path in reversed(history_paths(results)):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            previous = deque((r for r in csv.DictReader(stream) if r["source"] != "stopped_recheck"),
                             maxlen=tail.maxlen - len(tail))
        tail.extendleft(reversed(previous))
        if len(tail) == tail.maxlen:
            break
    prior = tail.popleft() if len(tail) > len(expected) else None
    if {r["domain"] for r in tail} != expected:
        raise ValueError("Latest legacy suffix does not match the regular roster")
    times = [datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")) for r in tail]
    # Do not join a partial run to stale rows from an earlier batch.
    if max(times) - min(times) > timedelta(minutes=45):
        raise ValueError("Ambiguous legacy batch duration")
    if prior and (min(times) - datetime.fromisoformat(prior["timestamp"].replace("Z", "+00:00"))).total_seconds() < 1800:
        raise ValueError("Ambiguous legacy batch boundary")
    return list(tail)


def technical_state(status, http):
    """Describe the probe vantage point. A manual marker has no network result."""
    if status == "SERVICE_STOPPED":
        return "UNOBSERVED"
    code = int(http) if str(http).isdigit() else None
    if status in {"DNS_FAIL", "TIMEOUT", "HTTP_ERROR"}:
        return "UNREACHABLE" if status == "DNS_FAIL" and code is None else "UNCERTAIN"
    if code in {401, 403, 429, 444, 521, 522} or status in {
        "CLOUDFLARE_OR_BLOCKED", "ONLINE_LOGIN_REQUIRED", "HTTP_444", "ALIVE_BLOCKED"
    }:
        return "RESTRICTED"
    if code is not None and 200 <= code < 400:
        return "REACHABLE"
    return "UNCERTAIN"
