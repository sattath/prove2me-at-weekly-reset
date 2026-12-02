"""Offline tests of candidate selection: fields, search fallback and source order."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

P2M = Path(__file__).resolve().parent.parent / "scripts" / "p2m.py"


def load_p2m():
    tmp = Path(tempfile.mkdtemp())
    old = {k: os.environ.get(k) for k in ("AUTOPROVER_DATA", "AUTOPROVER_STATE", "AUTOPROVER_CONFIG")}
    os.environ.update({"AUTOPROVER_DATA": str(tmp), "AUTOPROVER_STATE": str(tmp / "state"),
                       "AUTOPROVER_CONFIG": str(tmp / "none.json")})
    try:
        spec = importlib.util.spec_from_file_location(f"p2m_sel_{id(tmp)}", P2M)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return m


def mission(i, slug, status="Open"):
    """A mission as Prove2me 0.14.0 lists it: a `goals` list and a mission `status`."""
    return {"id": f"m{i}", "name": f"M{i}", "fields": [{"slug": slug}], "status": status,
            "goals": [{"theorem_id": f"root{i}", "status": status}]}


def old_mission(i, slug, status="Open"):
    """A mission as Prove2me listed it before 0.14.0: a single `main_theorem`."""
    return {"id": f"m{i}", "name": f"M{i}", "fields": [{"slug": slug}],
            "main_theorem": {"theorem_id": f"root{i}", "status": status}}


class FakeApi:
    def __init__(self, missions, leaves, theorems=(), saved=()):
        self.missions, self.leaves, self.theorems, self.saved = missions, leaves, list(theorems), list(saved)
        self.calls = []

    def get(self, path, **params):
        self.calls.append((path, params))
        if path == "/missions":
            o, n = params["offset"], params["limit"]
            return {"missions": self.missions[o:o + n], "total": len(self.missions)}
        if path.startswith("/theorems/") and path.endswith("/open-leaves"):
            return {"open_leaves": self.leaves.get(path.split("/")[2], [])}
        if path == "/theorems":
            assert "tags" not in params  # Prove2me's server-side tags filter returns HTTP 500
            return {"theorems": self.theorems}
        if path == "/saved":
            return {"saved": self.saved}
        raise AssertionError(path)


def leaf(tid, c=0):
    return {"theorem_id": tid, "theorem_name": tid, "closability": c}


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.m = load_p2m()

    def sel(self, **kw):
        return {**self.m.DEFAULT_CONFIG["selection"], **kw}

    def test_fields_filter_open_missions_and_rank_by_closability(self):
        missions = [mission(i, "quantum-information") for i in range(150)]
        missions += [mission(900, "number-theory"), mission(901, "quantum-information", status="Proved")]
        leaves = {"root3": [leaf("a", 0), leaf("b", 5)], "root900": [leaf("x")], "root901": [leaf("y")]}
        api = FakeApi(missions, leaves)
        rows = self.m._field_rows(api, self.sel(fields=["Quantum-Information"], missions_per_run=200))
        ids = [r["theorem_id"] for r in rows]
        self.assertEqual(ids[0], "b")  # highest closability first
        self.assertIn("a", ids)
        self.assertNotIn("x", ids)  # other field
        self.assertNotIn("y", ids)  # finished mission
        self.assertEqual(sum(1 for p, _ in api.calls if p == "/missions"), 2)  # paged 100 + 52

    def test_missions_per_run_caps_the_sample(self):
        api = FakeApi([mission(i, "tcs") for i in range(40)], {})
        self.m._field_rows(api, self.sel(fields=["tcs"], missions_per_run=7))
        self.assertEqual(sum(1 for p, _ in api.calls if p.endswith("/open-leaves")), 7)

    def test_search_only_without_fields_and_sorted(self):
        th = [{"theorem_id": "long", "vote_count": 1, "formal_statement": "x" * 50, "tags": ["q"]},
              {"theorem_id": "short", "vote_count": 1, "formal_statement": "x", "tags": []},
              {"theorem_id": "none", "vote_count": 0, "formal_statement": "", "tags": ["q"]}]
        cfg = {"selection": self.sel(sources=["search"])}
        rows = self.m._theorem_rows(FakeApi([], {}, th), cfg, "rev")
        self.assertEqual([r["theorem_id"] for r in rows], ["short", "long", "none"])
        cfg["selection"]["tags"] = ["Q"]  # filtered here, any tag matches
        rows = self.m._theorem_rows(FakeApi([], {}, th), cfg, "rev")
        self.assertEqual([r["theorem_id"] for r in rows], ["long", "none"])
        cfg = {"selection": self.sel(sources=["fields", "search"], fields=["tcs"])}
        api = FakeApi([mission(1, "tcs")], {"root1": [leaf("f")]}, th)
        rows = self.m._theorem_rows(api, cfg, "rev")
        self.assertEqual([r["theorem_id"] for r in rows], ["f"])  # fields replace the search

    def test_saved_comes_first(self):
        cfg = {"selection": self.sel(fields=["tcs"])}
        api = FakeApi([mission(1, "tcs")], {"root1": [leaf("f"), leaf("s")]},
                      saved=[{"theorem_id": "s", "theorem_name": "s"}])
        rows = self.m._theorem_rows(api, cfg, "rev")
        self.assertEqual([(r["theorem_id"], r["_source"]) for r in rows], [("s", "saved"), ("f", "field:M1")])

    def test_candidates_exclude_prefixes_and_log_the_shortlist(self):
        import contextlib
        import io
        import json

        class CandApi(FakeApi):
            def get(self, path, **params):
                if path == "/environments":
                    return {"environments": [{"is_default": True, "mathlib_rev": "rev"}]}
                if path.startswith("/theorems/") and not path.endswith("/open-leaves"):
                    tid = path.split("/")[2]
                    return {"theorem_id": tid, "theorem_name": tid, "status": "Open", "mathlib_rev": "rev",
                            "formal_statement": "x", "audits": []}
                return super().get(path, **params)

        api = CandApi([mission(1, "tcs")], {"root1": [leaf("OpenProblems.A", 9), leaf("Easy.B", 1)]})
        cfg = {**self.m.DEFAULT_CONFIG, "selection": self.sel(fields=["tcs"])}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.m.cmd_candidates(api, cfg, None)
        self.assertEqual([c["theorem_id"] for c in json.loads(buf.getvalue())], ["Easy.B"])
        logged = [e for e in self.m.ledger() if e.get("event") == "candidates"]
        self.assertEqual([c["theorem_id"] for c in logged[-1]["candidates"]], ["Easy.B"])
        self.assertEqual((logged[-1]["examined"], logged[-1]["dropped"]["excluded_prefix"]), (2, 1))
        lines = self.m.shortlist_lines(self.m.ledger())
        self.assertTrue(any("excluded prefix 1" in l for l in lines))
        self.assertEqual([m["name"] for m in logged[-1]["missions_sampled"]], ["M1"])
        self.assertEqual([(p["theorem_id"], p["reason"]) for p in logged[-1]["passed_over"]],
                         [("OpenProblems.A", "excluded_prefix")])
        self.assertTrue(any("missions/" in l and "2 open leaves" in l for l in lines))
        self.assertTrue(any("OpenProblems.A" in l and "excluded prefix" in l for l in lines))
        self.assertIn("1 not reached", lines[1])
        self.assertTrue(any("Easy.B" in l for l in lines))
        tried = [*self.m.ledger(), {"event": "result", "theorem_id": "Easy.B"}]
        self.assertIn("0 not reached", self.m.shortlist_lines(tried)[1])


class RefillTests(unittest.TestCase):
    """A run asks for a fresh shortlist when it has worked through one."""

    def setUp(self):
        self.m = load_p2m()

    def run_candidates(self, api, cfg):
        import contextlib
        import io
        import json
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            self.m.cmd_candidates(api, cfg, None)
        return [c["theorem_id"] for c in json.loads(buf.getvalue())]

    def test_refill_widens_the_sample_skips_offered_claims_and_caches_missions(self):
        class CandApi(FakeApi):
            def get(self, path, **params):
                if path == "/environments":
                    return {"environments": [{"is_default": True, "mathlib_rev": "rev"}]}
                if path.startswith("/theorems/") and not path.endswith("/open-leaves"):
                    tid = path.split("/")[2]
                    return {"theorem_id": tid, "theorem_name": tid, "status": "Open", "mathlib_rev": "rev",
                            "formal_statement": "x", "audits": []}
                return super().get(path, **params)

        missions = [mission(i, "tcs") for i in range(6)]
        leaves = {f"root{i}": [leaf(f"t{i}a", 1), leaf(f"t{i}b", 1)] for i in range(6)}
        api = CandApi(missions, leaves)
        sel = {**self.m.DEFAULT_CONFIG["selection"], "fields": ["tcs"], "missions_per_run": 2, "pool_size": 3}
        cfg = {**self.m.DEFAULT_CONFIG, "selection": sel}
        first = self.run_candidates(api, cfg)
        self.assertEqual(len(first), 3)
        # Nothing recorded for the 4th leaf of the first two missions; the refill still must not repeat
        # the 3 already offered, and looks at 4 missions now.
        second = self.run_candidates(api, cfg)
        self.assertFalse(set(first) & set(second))
        self.assertEqual(len(second), 3)
        third = self.run_candidates(api, cfg)
        self.assertFalse((set(first) | set(second)) & set(third))
        logged = [e for e in self.m.ledger() if e.get("event") == "candidates"]
        self.assertEqual([e["batch"] for e in logged], [1, 2, 3])
        self.assertEqual(len(logged[-1]["missions_sampled"]), 6)
        self.assertEqual(sum(1 for p, _ in api.calls if p == "/missions"), 1)  # listed once, then cached
        lines = self.m.shortlist_lines(self.m.ledger())
        self.assertIn("in 3 shortlists", lines[1])
        # All 12 leaves offered: a further refill is empty, which ends the run.
        self.run_candidates(api, cfg)
        self.assertEqual(self.run_candidates(api, cfg), [])


class MetaprogrammingTests(unittest.TestCase):
    def setUp(self):
        self.m = load_p2m()

    def test_rejected_commands_found_and_notation_allowed(self):
        bad = ("syntax \"t\" : tactic\nmacro_rules | `(tactic| t) => `(tactic| rfl)\n"
               "  local macro \"m\" : tactic => `(tactic| rfl)\nelab \"e\" : tactic => pure ()\n"
               "@[inherit_doc] scoped syntax \"s\" : term\nelab_rules : tactic | _ => pure ()\n"
               "declare_syntax_cat foo\n")
        msg = self.m.metaprogramming_problems(bad)
        self.assertEqual(len(msg), 1)
        for k in ("`syntax`", "`macro_rules`", "`macro`", "`elab`", "`elab_rules`", "`declare_syntax_cat`"):
            self.assertIn(k, msg[0])
        ok = ("local notation \"one\" => (1 : Nat)\nnotation \"two\" => (2 : Nat)\n"
              "infixl:65 \" +p \" => Nat.add\nnotation3 \"x\" => (1 : Nat)\n"
              "theorem solution : True := by\n  have macro_ok := trivial\n  exact trivial\n")
        self.assertEqual(self.m.metaprogramming_problems(ok), [])


class TestResetTests(unittest.TestCase):
    def test_pretend_reset_drives_the_window_rule(self):
        import time
        m = load_p2m()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        u = {"five_hour": {"utilization": 0.1}, "seven_day": {"utilization": 0.1, "resets_at": iso(time.time() + 5 * 86400)}}
        cfg = dict(m.DEFAULT_CONFIG)
        self.assertEqual(m.usage_decision(u, cfg)["kind"], "window")  # real reset days away
        old = os.environ.get("AUTOPROVER_TEST_RESET_AT")
        try:
            os.environ["AUTOPROVER_TEST_RESET_AT"] = iso(time.time() + 2 * 3600)
            d = m.usage_decision(u, cfg, mode="start-claim")
            self.assertTrue(d["go"], d)
            self.assertEqual(d["claim_budget_minutes"], cfg["minutes_per_claim"])
            os.environ["AUTOPROVER_TEST_RESET_AT"] = iso(time.time() + 3 * 60)
            self.assertEqual(m.usage_decision(u, cfg)["kind"], "window")  # inside the reset buffer
            os.environ["AUTOPROVER_TEST_RESET_AT"] = iso(time.time() + 2 * 3600)
            u["five_hour"]["utilization"] = 0.5
            self.assertEqual(m.usage_decision(u, cfg)["kind"], "limit")  # caps still apply
        finally:
            os.environ.pop("AUTOPROVER_TEST_RESET_AT", None) if old is None else os.environ.__setitem__("AUTOPROVER_TEST_RESET_AT", old)


class GoalsTests(unittest.TestCase):
    def setUp(self):
        self.m = load_p2m()

    def test_open_goals_new_and_old_shapes(self):
        m = {"goals": [{"theorem_id": "a", "status": "Open"}, {"theorem_id": "b", "status": "Proved"},
                       {"theorem_id": "c", "status": "Open", "deprecated_at": "2026-01-01"}]}
        self.assertEqual(self.m.open_goal_ids(m), ["a"])
        self.assertEqual(self.m.open_goal_ids(old_mission(1, "x")), ["root1"])
        self.assertEqual(self.m.open_goal_ids(old_mission(1, "x", "Proved")), [])
        self.assertEqual(self.m.open_goal_ids({"goals": []}), [])

    def test_field_rows_use_every_open_goal_and_ask_for_open_missions(self):
        multi = {**mission(1, "tcs"), "goals": [{"theorem_id": "g1", "status": "Open"},
                                                 {"theorem_id": "g2", "status": "Open"}]}
        api = FakeApi([multi, mission(2, "tcs", "Proved"), old_mission(3, "tcs")],
                      {"g1": [leaf("A")], "g2": [leaf("B")], "root2": [leaf("C")], "root3": [leaf("D")]})
        rows = self.m._field_rows(api, {**self.m.DEFAULT_CONFIG["selection"], "fields": ["tcs"]})
        self.assertEqual(sorted(r["theorem_id"] for r in rows), ["A", "B", "D"])
        self.assertTrue(all(p.get("status") == "Open" for path, p in api.calls if path == "/missions"))
        self.assertEqual(sorted(m["open_leaves"] for m in self.m.FIELD_SAMPLE), [1, 2])


class FieldsSnapshotTests(unittest.TestCase):
    def test_without_a_key_lists_the_snapshot_and_never_calls_the_api(self):
        import contextlib, io, json, types
        from unittest import mock
        m = load_p2m()
        m.CREDS = m.KEY_FILE = Path(tempfile.mkdtemp()) / "missing"
        out = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            os.environ.pop("PROVE2ME_CREDENTIALS", None)
            m.cmd_fields(FakeApi([], {}), {}, types.SimpleNamespace(q="QUANTUM", live=False))
        rows = json.loads(out.getvalue())
        self.assertIn("quantum-information", [r["slug"] for r in rows])
        self.assertTrue(all("quantum" in r["slug"] or "quantum" in r["name"].lower() for r in rows))


class ToolNoticeTests(unittest.TestCase):
    def test_notice_is_first_line_once_and_imports_still_parse(self):
        m = load_p2m()
        sol = Path(tempfile.mkdtemp()) / "Sol.lean"
        sol.write_text("import Mathlib\nimport Theorems.Thm_foo\n\ntheorem solution : True := trivial\n")
        m.add_tool_notice(sol)
        m.add_tool_notice(sol)  # idempotent
        lines = sol.read_text().splitlines()
        self.assertTrue(lines[0].startswith("-- Proved automatically by prove2me-at-weekly-reset ("))
        self.assertIn(m.SOURCE_URL, lines[0])
        self.assertEqual(lines[1], "import Mathlib")
        self.assertEqual(sum(1 for l in lines if "prove2me-at-weekly-reset" in l), 1)
        self.assertIn("Theorems.Thm_foo", m.platform_imports(sol.read_text()))


if __name__ == "__main__":
    unittest.main()
