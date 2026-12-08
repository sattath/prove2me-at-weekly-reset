"""Offline tests of the claim queue (scouts and parallel provers) and of skip memory.

Shortlists and usage readings are faked; nothing touches the network.
Run: python3 -m unittest discover -s tests
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import multiprocessing
import time
import unittest

from test_selection import FakeApi, leaf, load_p2m, mission


def go(budget=30):
    return {}, {"go": True, "kind": "ok", "reason": "ok", "claim_budget_minutes": budget}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.m = load_p2m()
        self.cfg = json.loads(json.dumps(self.m.DEFAULT_CONFIG))
        self.cfg["claim_limit"] = None
        self.cfg["dry_run"] = False
        self.lists = [[{"theorem_id": f"t{i}", "theorem_name": f"Fam{i}.thm", "source": "fields",
                        "closability": i, "statement_chars": 100} for i in range(1, 6)]]
        m = self.m

        def fake_shortlist(api, cfg):
            out = self.lists.pop(0) if self.lists else []
            m.ledger_append({"event": "candidates", "candidates": out})
            return out
        m.shortlist = fake_shortlist
        m.evaluate_usage = lambda cfg, mode, **kw: go()

    def call(self, cmd, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            getattr(self.m, "cmd_" + cmd)(None, self.cfg, argparse.Namespace(**kw))
        return json.loads(buf.getvalue())

    def fetched(self, tid):
        self.m.ledger_append({"event": "fetched", "theorem_id": tid, "theorem_name": f"N.{tid}"})

    def test_scout_then_prover(self):
        self.assertEqual(self.call("take", worker="p1")["status"], "scout")  # nothing queued, no scout yet
        c = self.call("next_candidate", worker="s")
        self.assertEqual((c["status"], c["theorem_id"]), ("candidate", "t5"))  # highest closability first
        # One scout active, max_scouts 2: the idle prover may scout too.
        self.assertEqual(self.call("take", worker="p1")["status"], "scout")
        self.fetched("t5")
        self.call("queue_add", theorem_id="t5", worker="s", note="induction on n")
        got = self.call("take", worker="p1")
        self.assertEqual((got["status"], got["theorem_id"], got["scout_note"], got["claim_budget_minutes"]),
                         ("claim", "t5", "induction on n", 30))
        self.assertTrue(got["fetch_file"].endswith("t5.json"))
        self.assertIn("Scratch_", got["scratch_file"])
        self.assertEqual(self.call("take", worker="p2")["status"], "scout")  # second scout allowed

    def test_second_scout_only_up_to_max_scouts(self):
        self.cfg["max_scouts"] = 1
        self.call("next_candidate", worker="s")
        self.assertEqual(self.call("take", worker="p1")["status"], "wait")

    def test_queue_depth_limits_scouting(self):
        self.cfg["max_parallel_claims"] = 2
        for _ in range(2):
            c = self.call("next_candidate", worker="s")
            self.fetched(c["theorem_id"])
            self.call("queue_add", theorem_id=c["theorem_id"], worker="s", note="")
        self.assertEqual(self.call("next_candidate", worker="s")["status"], "wait")
        self.call("take", worker="p1")
        self.assertEqual(self.call("next_candidate", worker="s")["status"], "candidate")

    def test_two_scouts_never_get_the_same_candidate(self):
        a = self.call("next_candidate", worker="s1")["theorem_id"]
        b = self.call("next_candidate", worker="s2")["theorem_id"]
        self.assertNotEqual(a, b)

    def test_refill_then_done_when_empty(self):
        self.lists = [[{"theorem_id": "a", "theorem_name": "A.a"}], [{"theorem_id": "b", "theorem_name": "B.b"}]]
        self.assertEqual(self.call("next_candidate", worker="s")["theorem_id"], "a")
        self.m.ledger_append({"event": "result", "theorem_id": "a", "status": "SKIPPED", "note": "(c) x"})
        self.assertEqual(self.call("next_candidate", worker="s")["theorem_id"], "b")
        self.m.ledger_append({"event": "result", "theorem_id": "b", "status": "SKIPPED", "note": "(c) x"})
        self.assertEqual(self.call("next_candidate", worker="s")["status"], "done")
        self.assertEqual(self.call("take", worker="p")["status"], "done")

    def test_consecutive_skips_end_scouting(self):
        self.cfg["max_consecutive_skips"] = 2
        for _ in range(2):
            tid = self.call("next_candidate", worker="s")["theorem_id"]
            self.m.ledger_append({"event": "result", "theorem_id": tid, "status": "SKIPPED", "note": "(c) x"})
        out = self.call("next_candidate", worker="s")
        self.assertEqual(out["status"], "done")
        self.assertIn("max_consecutive_skips", out["reason"])

    def test_usage_no_go_stops_everyone(self):
        c = self.call("next_candidate", worker="s")
        self.fetched(c["theorem_id"])
        self.call("queue_add", theorem_id=c["theorem_id"], worker="s", note="")
        self.m.evaluate_usage = lambda cfg, mode, **kw: ({}, {"go": False, "kind": "cap", "reason": "weekly cap"})
        self.assertEqual(self.call("take", worker="p1"), {"status": "stop", "reason": "weekly cap", "usage_kind": "cap"})
        self.assertEqual(self.call("next_candidate", worker="s")["status"], "stop")
        self.assertEqual(self.call("take", worker="p2")["status"], "stop")

    def test_failed_submission_cap_and_claim_limit_stop(self):
        self.cfg["claim_limit"] = 1
        c = self.call("next_candidate", worker="s")
        self.fetched(c["theorem_id"])
        self.call("queue_add", theorem_id=c["theorem_id"], worker="s", note="")
        self.assertEqual(self.call("take", worker="p")["status"], "claim")
        self.assertEqual(self.call("take", worker="p")["status"], "stop")

    def test_queue_add_needs_fetch_and_no_duplicates(self):
        with self.assertRaises(SystemExit):
            self.call("queue_add", theorem_id="t1", worker="s", note="")
        self.fetched("t1")
        self.call("queue_add", theorem_id="t1", worker="s", note="")
        with self.assertRaises(SystemExit):
            self.call("queue_add", theorem_id="t1", worker="s", note="")

    def test_give_up_effort_counts_from_take_not_fetch(self):
        self.fetched("t1")
        ev = self.m.ledger()
        ev[-1]["time"] = "2000-01-01T00:00:00Z"  # fetched long ago by the scout
        ev.append({"event": "taken", "theorem_id": "t1", "time": self.m.now()})
        ev.append({"event": "check", "theorem_id": "t1"})
        self.assertFalse(self.m.give_up_effort(self.cfg, "t1", ev, time.time())["ok"])

    def test_config_validation(self):
        for bad in (0, 9, True, "3"):
            path = self.m.DATA / "cfg.json"
            path.write_text(json.dumps({"max_parallel_claims": bad}))
            self.m.CONFIG_PATH = path
            with self.assertRaises(SystemExit):
                self.m.load_config()
        path.write_text(json.dumps({"max_parallel_claims": 4}))
        self.assertEqual(self.m.load_config()["max_parallel_claims"], 4)


def _append_many(state_dir, n):
    m = load_p2m()
    m.STATE = state_dir
    for i in range(n):
        m.ledger_append({"event": "x", "i": i, "pad": "y" * 3000})


class LockTests(unittest.TestCase):
    def test_parallel_ledger_appends_stay_whole_lines(self):
        m = load_p2m()
        ps = [multiprocessing.Process(target=_append_many, args=(m.STATE, 200)) for _ in range(4)]
        for p in ps:
            p.start()
        for p in ps:
            p.join()
        lines = (m.STATE / "ledger.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 800)
        for l in lines:
            json.loads(l)


class SkipMemoryTests(unittest.TestCase):
    def setUp(self):
        self.m = load_p2m()

    def test_skip_memory(self):
        ev = [{"event": "result", "theorem_id": "h1", "theorem_name": "HILL.PRG.a", "status": "SKIPPED", "note": "(c) x"},
              {"event": "result", "theorem_id": "h2", "theorem_name": "HILL.PRG.b", "status": "SKIPPED", "note": "(c) y"},
              {"event": "result", "theorem_id": "o", "theorem_name": "X.o", "status": "SKIPPED", "note": "(d) z"},
              {"event": "result", "theorem_id": "g1", "theorem_name": "G.g1", "status": "GAVE_UP",
               "note": "Remaining: the balance clause. Done: ..."},
              {"event": "result", "theorem_id": "g2", "theorem_name": "G.g2", "status": "GAVE_UP", "note": "no idea"},
              {"event": "result", "theorem_id": "g3", "theorem_name": "G.g3", "status": "GAVE_UP", "note": "Remaining: a"},
              {"event": "result", "theorem_id": "g3", "theorem_name": "G.g3", "status": "GAVE_UP", "note": "Remaining: b"}]
        fam, resume = self.m.skip_memory(ev)
        self.assertEqual(fam, {"HILL.PRG": 2})
        self.assertEqual(set(resume), {"g1"})  # one hand-off, tried once

    def test_shortlist_resumes_handoffs_and_demotes_skipped_families(self):
        m = self.m
        m.LOGS.mkdir(parents=True, exist_ok=True)
        (m.LOGS / "20261101-000000.jsonl").write_text("\n".join(json.dumps(e) for e in [
            {"event": "result", "theorem_id": "HILL.PRG.a", "theorem_name": "HILL.PRG.a", "status": "SKIPPED", "note": "(c) x"},
            {"event": "result", "theorem_id": "HILL.PRG.b", "theorem_name": "HILL.PRG.b", "status": "SKIPPED", "note": "(c) x"},
            {"event": "result", "theorem_id": "Old.g", "theorem_name": "Old.g", "status": "GAVE_UP", "note": "Remaining: z"},
        ]) + "\n")

        class CandApi(FakeApi):
            def get(self, path, **params):
                if path == "/environments":
                    return {"environments": [{"is_default": True, "mathlib_rev": "rev"}]}
                if path.startswith("/theorems/") and not path.endswith("/open-leaves"):
                    tid = path.split("/")[2]
                    return {"theorem_id": tid, "theorem_name": tid, "status": "Open", "mathlib_rev": "rev",
                            "formal_statement": "x", "audits": []}
                return super().get(path, **params)

        api = CandApi([mission(1, "tcs")], {"root1": [leaf("HILL.PRG.c", 9), leaf("Easy.B", 1)]})
        cfg = json.loads(json.dumps(m.DEFAULT_CONFIG))
        cfg["selection"]["fields"] = ["tcs"]
        out = m.shortlist(api, cfg)
        self.assertEqual([c["theorem_id"] for c in out], ["Old.g", "Easy.B", "HILL.PRG.c"])
        self.assertEqual(out[0]["source"], "resume")
        self.assertIn("Remaining: z", out[0]["handoff"])
        self.assertEqual(out[2]["family_c_skips"], 2)
        cfg["selection"]["pool_size"] = 2
        m.STATE = m.STATE.parent / "state2"
        out = m.shortlist(api, cfg)
        self.assertEqual([c["theorem_id"] for c in out], ["Old.g", "Easy.B"])


if __name__ == "__main__":
    unittest.main()
