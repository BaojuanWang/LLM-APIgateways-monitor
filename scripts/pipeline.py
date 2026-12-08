"""
LLM中转站监测流水线
运行位置: scripts/pipeline.py
"""

import csv
import hashlib
import io
import json
import re
import time
import random
import warnings
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from requests.packages.urllib3.exceptions import InsecureRequestWarning
warnings.filterwarnings("ignore", category=InsecureRequestWarning)

BASE_DIR    = Path(__file__).parent.parent
DATA_DIR    = BASE_DIR / "data"
RESULTS_DIR = BASE_DIR / "results"

HVOY_CSV    = DATA_DIR / "hvoy_latest.csv"
MANUAL_CSV  = DATA_DIR / "manual_sites.csv"
MASTER_SITES_CSV = DATA_DIR / "master_sites.csv"   # discovery-layer confirmed list
RESULTS_CSV = RESULTS_DIR / "monitor_results.csv"  # immutable legacy history
HISTORY_DIR = RESULTS_DIR / "history"
MAX_HISTORY_BYTES = 50 * 1024 * 1024  # rotate well below GitHub's 100 MiB limit
REVIEW_CSV  = RESULTS_DIR / "needs_review.csv"

TIMEOUT     = 15
MAX_WORKERS = 10
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

RESULT_FIELDS = [
    "timestamp", "domain", "platform_name", "source",
    "online_status", "http_status", "final_url",
    "page_title", "html_hash", "redirect_chain", "error"
]

REVIEW_FIELDS = [
    "checked_at", "domain", "platform_name", "source",
    "online_status", "final_url", "error", "note"
]

STOPPED_SERVICES = {
    "api.uglycat.cc": {
        "platform_name": "uglycat",
        "marked_since": "2026-06-17T04:13:56Z",
        "final_url": "https://api.uglycat.cc/",
        "note": "人工确认：网站公告显示服务已停止维护，不是 DNS/服务器挂掉。",
    },
}


def extract_domain(url):
    if not url:
        return None
    url = str(url).strip()
    url = re.sub(r'^https?://', '', url)
    return url.split('/')[0].split('?')[0].lower() or None


def html_hash(text):
    return hashlib.md5(text.encode("utf-8", errors="ignore")).hexdigest()[:12] if text else ""


def classify_status(resp=None, error=None):
    if error:
        err = str(error).lower()
        if "timeout" in err: return "TIMEOUT"
        if any(x in err for x in ["dns", "name", "resolve", "nodename"]): return "DNS_FAIL"
        return "HTTP_ERROR"
    code  = resp.status_code
    lower = (resp.text[:3000] if resp.text else "").lower()
    if "cloudflare" in lower and ("challenge" in lower or "checking your browser" in lower):
        return "CLOUDFLARE_OR_BLOCKED"
    if any(x in lower for x in ["domain for sale", "buy this domain", "域名出售"]):
        return "PARKED_OR_FOR_SALE"
    if code == 200:  return "ONLINE"
    if code in (301, 302, 303, 307, 308): return "REDIRECTED"
    if code in (401, 403): return "ONLINE_LOGIN_REQUIRED"
    if code == 429:  return "ONLINE"
    if code in (521, 522): return "CLOUDFLARE_OR_BLOCKED"
    if code >= 500:  return "HTTP_ERROR"
    return f"HTTP_{code}"


def extract_title(text):
    if not text: return ""
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip()[:120] if m else ""


def load_platforms():
    platforms = {}

    if HVOY_CSV.exists():
        with open(HVOY_CSV, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                domain = extract_domain(row.get("domain", ""))
                if domain:
                    platforms[domain] = {
                        "domain":        domain,
                        "platform_name": row.get("platform_name", ""),
                        "source":        "hvoy",
                    }
        print(f"hvoy来源: {len(platforms)} 个")
    else:
        print(f"⚠️  找不到 {HVOY_CSV}")

    manual_count = 0
    if MANUAL_CSV.exists():
        with open(MANUAL_CSV, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                domain = extract_domain(row.get("domain", ""))
                if domain and domain not in platforms:
                    platforms[domain] = {
                        "domain":        domain,
                        "platform_name": row.get("platform_name", ""),
                        "source":        row.get("source", "manual"),
                    }
                    manual_count += 1
    else:
        print(f"⚠️  找不到 {MANUAL_CSV}")

    disc_count = 0
    if MASTER_SITES_CSV.exists():
        with open(MASTER_SITES_CSV, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                domain = extract_domain(row.get("domain", ""))
                if domain and domain not in platforms:
                    platforms[domain] = {
                        "domain":        domain,
                        "platform_name": row.get("platform_name", ""),
                        "source":        "discovery",
                    }
                    disc_count += 1

    stopped_count = 0
    for domain, info in STOPPED_SERVICES.items():
        if domain not in platforms:
            platforms[domain] = {
                "domain":        domain,
                "platform_name": info.get("platform_name", ""),
                "source":        "manual_stopped",
            }
            stopped_count += 1
        elif info.get("platform_name") and not platforms[domain].get("platform_name"):
            platforms[domain]["platform_name"] = info["platform_name"]

    print(f"manual来源新增: {manual_count} 个")
    print(f"discovery来源新增: {disc_count} 个")
    print(f"人工停止维护标记: {len(STOPPED_SERVICES)} 个（新增 {stopped_count} 个）")
    print(f"合并去重后共: {len(platforms)} 个平台")
    return list(platforms.values())


def stopped_service_result(p):
    domain = p["domain"]
    info = STOPPED_SERVICES[domain]
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = {f: "" for f in RESULT_FIELDS}
    result.update({
        "timestamp":     ts,
        "domain":        domain,
        "platform_name": p.get("platform_name") or info.get("platform_name", ""),
        "source":        "manual_stopped",
        "online_status": "SERVICE_STOPPED",
        "final_url":     info.get("final_url", f"https://{domain}/"),
        "page_title":    "Manual: service stopped",
        "error":         info.get("note", "人工确认：服务已停止维护。"),
    })
    return result


def check_one(p):
    domain = p["domain"]
    if domain in STOPPED_SERVICES:
        return stopped_service_result(p)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = {f: "" for f in RESULT_FIELDS}
    result.update({
        "timestamp":     ts,
        "domain":        domain,
        "platform_name": p.get("platform_name", ""),
        "source":        p.get("source", ""),
    })

    if domain.startswith("www."):
        urls_to_try = [f"https://{domain}", f"http://{domain}"]
    else:
        urls_to_try = [f"https://{domain}", f"https://www.{domain}", f"http://{domain}"]

    time.sleep(random.uniform(0.3, 1.0))
    last_error = None

    for url in urls_to_try:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT,
                                allow_redirects=True, verify=False)
            result["http_status"]    = resp.status_code
            result["final_url"]      = str(resp.url)
            result["redirect_chain"] = " -> ".join(
                [str(r.url) for r in resp.history] + [str(resp.url)]
            ) if resp.history else str(resp.url)
            result["online_status"]  = classify_status(resp=resp)
            result["page_title"]     = extract_title(resp.text)
            result["html_hash"]      = html_hash(resp.text)
            if result["online_status"] != "HTTP_ERROR":
                return result
        except Exception as e:
            last_error = e
            continue

    if last_error:
        result["online_status"] = classify_status(error=last_error)
        result["error"]         = str(last_error)[:200]
    return result


def append_results(results, *, regular_batch=False):
    """Rotate before a UTF-8 record would exceed the cap, keeping CSV rows intact."""
    if not results:
        return None
    def encode(row):
        stream = io.StringIO(newline="")
        csv.DictWriter(stream, fieldnames=RESULT_FIELDS).writerow(row)
        return stream.getvalue().encode("utf-8")

    header = b"\xef\xbb\xbf" + encode(dict(zip(RESULT_FIELDS, RESULT_FIELDS)))
    records = [encode(row) for row in results]
    if any(len(header) + len(record) > MAX_HISTORY_BYTES for record in records):
        raise ValueError("One result exceeds the shard limit")
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"monitor_results_{datetime.now(timezone.utc):%Y-%m}"
    part = 1
    parts = []
    pos = 0
    while pos < len(records):
        name = stem if part == 1 else f"{stem}_{part:04d}"
        path = HISTORY_DIR / f"{name}.csv"
        size = path.stat().st_size if path.exists() else 0
        # Always append chronologically if a previous rotation left some free space.
        successor = HISTORY_DIR / f"{stem}_{part + 1:04d}.csv"
        part += 1
        if successor.exists() or (size or len(header)) + len(records[pos]) > MAX_HISTORY_BYTES:
            continue
        with path.open("ab") as stream:
            if not size:
                stream.write(header)
            start = stream.tell()
            while pos < len(records) and stream.tell() + len(records[pos]) <= MAX_HISTORY_BYTES:
                stream.write(records[pos])
                pos += 1
            parts.append({"file": path.name, "start": start, "end": stream.tell()})
    if regular_batch:
        manifest = HISTORY_DIR.parent / "latest_monitor_batch.json"
        temp = manifest.with_suffix(".tmp")
        temp.write_text(json.dumps({"count": len(records), "parts": parts}) + "\n")
        temp.replace(manifest)
    return path


def append_needs_review(results):
    """把本轮 TIMEOUT 的站点追加到 needs_review.csv，供人工用国内网络确认。"""
    timeout_results = [r for r in results if r.get("online_status") == "TIMEOUT"]
    if not timeout_results:
        return 0

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    file_exists = REVIEW_CSV.exists()

    with open(REVIEW_CSV, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=REVIEW_FIELDS)
        if not file_exists:
            writer.writeheader()
        for r in timeout_results:
            writer.writerow({
                "checked_at":    r["timestamp"],
                "domain":        r["domain"],
                "platform_name": r["platform_name"],
                "source":        r["source"],
                "online_status": r["online_status"],
                "final_url":     r["final_url"],
                "error":         r["error"],
                "note":          "需要手动确认：本轮检测超时，可能是网络/IP/站点不稳定",
            })

    return len(timeout_results)


def print_summary(results):
    from collections import Counter
    counts = Counter(r["online_status"] for r in results)
    print("\n── 检测结果小结 ──")
    for status, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {status:<30} {n}")


def main():
    print(f"\n{'='*50}")
    print(f"开始检测  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*50}")

    platforms = load_platforms()
    if not platforms:
        print("没有平台可检测，退出")
        return

    print(f"\n正在检测 {len(platforms)} 个平台...\n")
    results = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = {ex.submit(check_one, p): p for p in platforms}
        done = 0
        for future in as_completed(futures):
            done += 1
            r = future.result()
            results.append(r)
            print(f"  [{done:3d}/{len(platforms)}] {r['domain']:<35} {r['online_status']}")

    history_path = append_results(results, regular_batch=True)
    review_count = append_needs_review(results)
    print_summary(results)

    print(f"\n✅ 结果已追加到 {history_path}")
    if review_count:
        print(f"⚠️  {review_count} 个超时站点已追加到 {REVIEW_CSV}，请手动确认")
    else:
        print(f"✅ 本轮无超时站点")


if __name__ == "__main__":
    main()
