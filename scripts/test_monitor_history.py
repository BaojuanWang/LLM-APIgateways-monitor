"""Offline regression tests. Run python -m unittest discover -s scripts -p test_monitor_history.py."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor_history as history
import model_price_probe
import monitor_runner
import pipeline
import recheck_stopped
import screenshot
import summarize
import summarize_runner as summary


def record(domain, stamp, label="ONLINE", http="200", source="hvoy"):
    fields = dict.fromkeys(pipeline.RESULT_FIELDS, "")
    fields.update(domain=domain, timestamp=stamp, online_status=label, http_status=http, source=source)
    return fields


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.results = Path(temp.name) / "results"
        self.results.mkdir()
        self.history = self.results / "history"
        for module, name, value in [
            (pipeline,"HISTORY_DIR",self.history), (summarize,"HISTORY_DIR",self.history),
            (summarize,"RESULTS_CSV",self.results/"monitor_results.csv"),
            (recheck_stopped,"RECHECK_CSV",self.results/"stopped_service_rechecks.csv"),
            (monitor_runner,"RECHECK_CSV",self.results/"stopped_service_rechecks.csv"),
        ]:
            self.enterContext(patch.object(module,name,value))

    def test_rotation_and_mirrored_recheck(self):
        legacy = record("old.example","2026-06-13T00:00:00Z")
        with summarize.RESULTS_CSV.open("w",newline="",encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream,pipeline.RESULT_FIELDS)
            writer.writeheader()
            writer.writerow(legacy)
        original = summarize.RESULTS_CSV.read_bytes()
        rows = [record(f"a{i}.example",f"2026-12-08T00:{i:02d}:00Z") for i in range(8)]
        for row in rows:
            row["page_title"] = '中文,"quoted"\nnext line'
        with patch.object(pipeline,"MAX_HISTORY_BYTES",370):
            pipeline.append_results(rows,regular_batch=True)
            self.assertEqual(history.latest_batch(self.results),rows)
            check = record("stop.example","2026-12-09T00:00:00Z","DNS_FAIL","","stopped_recheck")
            marker = {"stop.example":{"platform_name":"test"}}
            with patch.object(pipeline,"STOPPED_SERVICES",marker), patch.object(pipeline,"check_one",return_value=check):
                recheck_stopped.main()
                self.assertIn("stop.example",marker)
        self.assertGreater(len(list(self.history.glob("*.csv"))),1)
        self.assertTrue(all(p.stat().st_size <=370 for p in self.history.glob("*.csv")))
        self.assertEqual(list(summarize.iter_result_rows()),[legacy,*rows,check])
        self.assertEqual(history.latest_batch(self.results),rows)
        with recheck_stopped.RECHECK_CSV.open(encoding="utf-8-sig",newline="") as stream:
            self.assertEqual(list(csv.DictReader(stream)),[check])
        self.assertEqual(summarize.RESULTS_CSV.read_bytes(),original)

    def test_oversize_record_does_not_partially_append(self):
        rows=[record("a.example","2026-12-01T00:00:00Z")]*2
        rows[1]=dict(rows[1],page_title="x"*500)
        with patch.object(pipeline,"MAX_HISTORY_BYTES",400),self.assertRaises(ValueError):
            pipeline.append_results(rows)
        self.assertFalse(self.history.exists())

    def test_current_and_ever_seen(self):
        one=record("stale.example","2026-06-13T00:00:00Z")
        stop=record("stop.example","2026-06-15T00:00:00Z","SERVICE_STOPPED","","manual_stopped")
        check=record("stop.example","2026-06-14T00:00:00Z","ONLINE","200","stopped_recheck")
        pipeline.append_results([one,check,stop])
        platforms=summarize.load_results()
        result={r["domain"]:r for r in summary.current_rows(platforms,[stop])}
        self.assertEqual(result["stale.example"]["current_state"],"NOT_IN_BATCH")
        self.assertEqual(result["stale.example"]["ever_seen_alive"],"yes")
        self.assertEqual(result["stop.example"]["current_state"],"MANUAL_STOPPED")
        self.assertEqual(result["stop.example"]["technical_state"],"UNOBSERVED")
        self.assertEqual(result["stop.example"]["network_checks"],1)
        self.assertEqual(result["stop.example"]["last_network_status"],"ONLINE")
        self.assertEqual(summarize.classify_overall(platforms["stop.example"]["status_counts"]),"ALIVE")

    def test_recovery_has_a_date_and_survives_later_dns_failures(self):
        domain="stop.example"
        recheck_stopped.append_rechecks([
            record(domain,"2026-07-02T01:00:00Z"),record(domain,"2026-07-10T01:00:00Z","DNS_FAIL","")])
        for since,should_resume in [("2026-07-01",True),("2026-07-03",False)]:
            markers={domain:{"marked_since":since}}
            probes=[]
            with patch.object(pipeline,"STOPPED_SERVICES",markers), patch.object(pipeline,"load_platforms",return_value=[{"domain":domain}]), patch.object(pipeline,"main",side_effect=lambda:probes.append((domain not in pipeline.STOPPED_SERVICES,pipeline.load_platforms()))):
                monitor_runner.main()
            self.assertEqual(probes,[(should_resume,[{"domain":domain}])])
            self.assertIn(domain,markers)

    def test_legacy_suffix_requires_full_roster_and_separate_batch(self):
        rows=[record("a.example","2026-06-13T00:01:00Z"),record("b.example","2026-06-13T00:08:00Z")]
        exp={"a.example","b.example"}
        pipeline.append_results(rows)
        self.assertEqual(history.latest_batch(self.results,exp),rows)
        pipeline.append_results([record("a.example","2026-06-14T00:00:00Z")])
        with self.assertRaises(ValueError):
            history.latest_batch(self.results,exp)

    def test_reachability_is_independent_of_business_status(self):
        for code in ("401","403","429","521","522"):
            self.assertEqual(history.technical_state("ONLINE",code),"RESTRICTED")
        self.assertEqual(history.technical_state("DNS_FAIL",""),"UNREACHABLE")
        self.assertEqual(history.technical_state("DNS_FAIL","502"),"UNCERTAIN")
        self.assertEqual(history.technical_state("TIMEOUT",""),"UNCERTAIN")
        self.assertEqual(history.technical_state("ONLINE","200"),"REACHABLE")

    def test_summary_csv_contract(self):
        legacy_columns = [
            "domain", "platform_name", "current_state", "latest_status",
            "latest_timestamp", "recent_statuses", "consecutive_non_alive",
            "ever_seen_alive", "last_seen_alive", "first_seen", "total_checks",
        ]
        prior = [
            record("stale.example", "2026-06-01T00:00:00Z"),
            record("down.example", "2026-12-07T06:00:00Z", "DNS_FAIL", ""),
            record("down.example", "2026-12-07T12:00:00Z", "DNS_FAIL", ""),
        ]
        stamp = "2026-12-08T00:00:00Z"
        batch = [
            record("up.example", stamp),
            record("uncertain.example", stamp, "TIMEOUT", ""),
            record("down.example", stamp, "DNS_FAIL", ""),
            record("marked.example", stamp, "SERVICE_STOPPED", "", "manual_stopped"),
        ]
        pipeline.append_results(prior)
        pipeline.append_results(batch, regular_batch=True)
        output = self.results / "current_status.csv"
        review = self.results / "current_needs_review.csv"
        with (patch.object(summary, "RESULTS_DIR", self.results),
              patch.object(summary, "CURRENT_STATUS_CSV", output),
              patch.object(summary, "CURRENT_REVIEW_CSV", review)):
            summary.save_current_status(summarize.load_results())
        with output.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            columns = reader.fieldnames
            rows = {r["domain"]: r for r in reader}
        self.assertEqual(columns[:len(legacy_columns)], legacy_columns)
        self.assertEqual(len(set(columns)), len(columns))
        self.assertEqual({d: r["current_state"] for d, r in rows.items()}, {
            "up.example": "ALIVE", "uncertain.example": "UNCERTAIN", "down.example": "DEAD",
            "marked.example": "MANUAL_STOPPED", "stale.example": "NOT_IN_BATCH",
        })
        self.assertEqual(rows["stale.example"]["ever_seen_alive"], "yes")
        self.assertEqual(rows["marked.example"]["network_checks"], "0")
        with review.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            self.assertEqual(reader.fieldnames, columns)
            self.assertEqual({r["domain"] for r in reader}, rows.keys() - {"up.example"})

    def test_screenshot_and_price_inputs_after_a_later_recheck(self):
        stamp = "2026-12-08T00:00:00Z"
        batch = [
            record("up.example", stamp),
            record("blocked.example", stamp, "CLOUDFLARE_OR_BLOCKED", "403"),
            record("marked.example", stamp, "SERVICE_STOPPED", "", "manual_stopped"),
        ]
        pipeline.append_results(batch, regular_batch=True)
        pipeline.append_results([record("marked.example", "2026-12-09T00:00:00Z",
                                        source="stopped_recheck")])
        with (patch.object(screenshot, "RESULTS_DIR", self.results),
              patch.object(screenshot, "CONFIRMED_BLOCKED_CSV", self.results / "confirmed.csv")):
            sites, screenshot_time, manual, blocked = screenshot.load_latest_round()
        self.assertEqual(set(sites), {"up.example"})
        self.assertEqual([r["domain"] for r in manual], ["blocked.example"])
        self.assertEqual(blocked, manual)
        with (patch.object(model_price_probe, "RESULTS_CSV", self.results / "monitor_results.csv"),
              patch.object(model_price_probe, "MAX_SITES", 0)):
            prices, price_time = model_price_probe.load_latest_round()
        self.assertEqual({r["domain"]: r["online_status"] for r in prices},
                         {r["domain"]: r["online_status"] for r in batch})
        self.assertEqual((screenshot_time, price_time), (stamp, stamp))


if __name__=="__main__":
    unittest.main()
