"""Run the regular monitor with stopped-service recovery and input validation."""

import csv
from pathlib import Path

import pipeline
from domain_utils import is_valid_host

BASE_DIR = Path(__file__).parent.parent
RECHECK_CSV = BASE_DIR / "results" / "stopped_service_rechecks.csv"

REACHABLE_STATUSES = {
    "ONLINE",
    "ONLINE_LOGIN_REQUIRED",
    "CLOUDFLARE_OR_BLOCKED",
    "REDIRECTED",
    "HTTP_444",
}


def reachable_rechecks():
    latest = {}
    if not RECHECK_CSV.exists():
        return latest

    with open(RECHECK_CSV, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            domain = row.get("domain", "").strip().lower()
            timestamp = row.get("timestamp", "")
            if row.get("online_status") not in REACHABLE_STATUSES:
                continue
            if timestamp < pipeline.STOPPED_SERVICES.get(domain, {}).get("marked_since", ""):
                continue
            if not domain:
                continue
            if domain not in latest or timestamp > latest[domain].get("timestamp", ""):
                latest[domain] = row
    return latest


def validated_platform_loader(original_loader):
    """Wrap pipeline.load_platforms and drop malformed or placeholder domains."""

    def load_validated():
        platforms = original_loader()
        valid = []
        rejected = []
        for platform in platforms:
            domain = platform.get("domain", "")
            if is_valid_host(domain):
                valid.append(platform)
            else:
                rejected.append(domain or "<empty>")

        if rejected:
            print(
                f"跳过 {len(rejected)} 个无效域名输入: "
                + ", ".join(sorted(set(rejected))[:20])
            )
        return valid

    return load_validated


def main():
    rechecks = reachable_rechecks()

    # Restore configuration after the run. A later DNS failure cannot renew a
    # superseded human declaration. A dated new declaration can supersede old checks.
    original_stopped = pipeline.STOPPED_SERVICES
    original_loader = pipeline.load_platforms
    resumed = sorted(set(original_stopped) & set(rechecks))
    try:
        if resumed:
            print("复查后恢复常规监控:", ", ".join(resumed))
        # Keep manually listed domains in the roster even after resuming real probes.
        platforms = validated_platform_loader(original_loader)()
        pipeline.load_platforms = lambda: platforms
        pipeline.STOPPED_SERVICES = {d: v for d, v in original_stopped.items() if d not in resumed}
        pipeline.main()
    finally:
        pipeline.STOPPED_SERVICES = original_stopped
        pipeline.load_platforms = original_loader

if __name__ == "__main__":
    main()
