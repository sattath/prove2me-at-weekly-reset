"""Offline tests for the minimum effort before GAVE_UP / OUT_OF_TIME (`p2m record`, exit 11).

Run: python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import unittest

from test_usage_gate import Base


def iso(minutes_ago: float) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class GiveUpTests(Base):
    def ledger(self, *events):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "ledger.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    def recorded(self):
        f = self.state / "ledger.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines() if '"event": "result"' in l]

    def claim(self, minutes_ago, checks=1, budget=40):
        usage = {"time": iso(minutes_ago + 1), "event": "usage",
                 "decision": {"go": True, "mode": "start-claim", "claim_budget_minutes": budget}}
        fetched = {"time": iso(minutes_ago), "event": "fetched", "theorem_id": "T", "theorem_name": "t"}
        check = {"time": iso(0), "event": "check", "theorem_id": "T", "ok": False}
        return [usage, fetched] + [check] * checks

    def record(self, status="GAVE_UP"):
        return self.p2m("record", "T", "t", "--status", status, "--note", "x")

    def test_too_early_is_refused(self):
        self.ledger(*self.claim(minutes_ago=2))
        rc, out, err = self.record()
        self.assertEqual(rc, 11)
        self.assertIn("too early", err)
        self.assertEqual(self.recorded(), [])

    def test_out_of_time_too_early_is_refused(self):
        self.ledger(*self.claim(minutes_ago=2))
        self.assertEqual(self.record("OUT_OF_TIME")[0], 11)

    def test_enough_time_and_a_check_is_recorded(self):
        self.ledger(*self.claim(minutes_ago=16))
        rc, out, err = self.record()
        self.assertEqual((rc, out.strip()), (0, "recorded"))
        self.assertEqual(self.recorded()[0]["status"], "GAVE_UP")

    def test_needs_a_check(self):
        self.ledger(*self.claim(minutes_ago=30, checks=0))
        rc, out, err = self.record()
        self.assertEqual(rc, 11)
        self.assertIn("no `p2m check`", err)

    def test_short_budget_halves_the_minimum(self):
        self.ledger(*self.claim(minutes_ago=6, budget=10))  # near the reset: 5 minutes suffice
        self.assertEqual(self.record()[0], 0)

    def test_skipped_needs_no_effort(self):
        self.ledger(*self.claim(minutes_ago=0, checks=0))
        self.assertEqual(self.record("SKIPPED")[0], 0)

    def test_minimum_is_configurable(self):
        self.config.write_text(json.dumps({"minutes_per_claim": 40, "min_minutes_before_giving_up": 0}))
        self.ledger(*self.claim(minutes_ago=0, checks=0))
        self.assertEqual(self.record()[0], 0)

    def test_status_reports_claim_limit(self):
        self.config.write_text(json.dumps({"minutes_per_claim": 40, "max_claims_per_run": 3}))
        code = ("import importlib.util,json,sys;s=importlib.util.spec_from_file_location('p',sys.argv[1]);"
                "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);c=m.load_config();"
                "print(json.dumps([c['claim_limit'],'max_claims_per_run' in c,c['min_minutes_before_giving_up']]))")
        import subprocess, sys
        from test_usage_gate import P2M
        p = subprocess.run([sys.executable, "-c", code, str(P2M)], capture_output=True, text=True, env=self.env)
        self.assertEqual(json.loads(p.stdout), [None, False, 15])


if __name__ == "__main__":
    unittest.main()
