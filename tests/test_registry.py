"""Offline tests for `p2m register` (the registry mission).

The Api is replaced by a fake that serves canned comment pages and records POSTs;
nothing here touches the network, and no comment is ever really posted.

Run: python3 -m unittest discover -s tests
"""
import importlib.util
import io
import json
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path

P2M = Path(__file__).resolve().parent.parent / "scripts" / "p2m.py"
MID = "22222222-2222-2222-2222-222222222222"


def sid(n: int) -> str:
    return f"33333333-3333-3333-3333-{n:012d}"


def tid(n: int) -> str:
    return f"11111111-1111-1111-1111-{n:012d}"


def load():
    spec = importlib.util.spec_from_file_location("p2m_registry", P2M)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Registry(unittest.TestCase):
    def setUp(self):
        self.m = load()
        tmp = Path(tempfile.mkdtemp())
        self.m.STATE = tmp / "state"
        self.m.LOGS = tmp / "logs"
        self.m.LOGS.mkdir()
        self.posts = []
        self.comments = []      # what the mission's discussion holds
        self.comments_error = None
        self.post_error_for = set()
        test = self

        class FakeApi(self.m.Api):
            def _http(self, method, path, *, json_body=None, form=None, auth=True, retry=True):
                route = path.split("?")[0]
                if route != f"/missions/{MID}/comments":
                    raise RuntimeError(f"{method} {route} -> HTTP 404: not found")
                if method == "POST":
                    if any(s in json_body["body_md"] for s in test.post_error_for):
                        raise RuntimeError("POST -> HTTP 500: boom")
                    test.posts.append((path, json_body, retry))
                    return {"id": "new-comment-id"}
                if test.comments_error:
                    raise test.comments_error
                q = dict(p.split("=", 1) for p in path.split("?", 1)[1].split("&")) if "?" in path else {}
                off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
                return {"comments": json.loads(json.dumps(test.comments[off:off + lim])),
                        "pagination": {"total": len(test.comments)}}

        self.api = FakeApi()
        self.cfg = json.loads(json.dumps(self.m.DEFAULT_CONFIG))
        self.cfg["dry_run"] = False
        self.cfg["registry_mission_id"] = MID

    # --- helpers -----------------------------------------------------------------------

    def earlier_run(self, run: str, *events: dict) -> None:
        (self.m.LOGS / f"{run}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))

    @staticmethod
    def result(n: int, status="ACCEPTED", proof_type="prove", name=None) -> dict:
        return {"event": "result", "theorem_id": tid(n), "theorem_name": name or f"Foo.thm{n}",
                "proof_type": proof_type, "submission_id": sid(n), "status": status}

    def run_register(self, **kw) -> dict:
        args = Namespace(limit=kw.get("limit"), only=kw.get("only"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.m.cmd_register(self.api, self.cfg, args)
        return json.loads(buf.getvalue())

    def bodies(self) -> list[str]:
        return [b["body_md"] for _, b, _ in self.posts]

    # --- tests -------------------------------------------------------------------------

    def test_off_without_mission(self):
        self.cfg["registry_mission_id"] = ""
        self.earlier_run("20261201-000000", self.result(1))
        self.assertEqual(self.run_register()["status"], "off")
        self.assertEqual(self.posts, [])

    def test_dry_run_posts_nothing(self):
        self.cfg["dry_run"] = True
        self.earlier_run("20261201-000000", self.result(1), self.result(2))
        out = self.run_register()
        self.assertEqual(out, {"status": "dry_run", "would_consider": 2})
        self.assertEqual(self.posts, [])

    def test_posts_accepted_only_with_links(self):
        self.earlier_run("20261201-000000", self.result(1), self.result(2, status="FAILED"),
                         {"event": "result", "theorem_id": tid(3), "status": "SKIPPED"})
        self.m.ledger_append(self.result(4, status="SKETCH_ACCEPTED"))
        self.m.ledger_append(self.result(5, proof_type="disprove"))
        out = self.run_register()
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["posted"], [sid(1), sid(4), sid(5)])
        b = self.bodies()
        self.assertTrue(b[0].startswith(f"Proved [Foo.thm1](p2m:theorem/{tid(1)}): [solution](p2m:solution/{sid(1)})"))
        self.assertIn(self.m.SOURCE_URL, b[0])
        self.assertTrue(b[1].startswith(f"Reduced [Foo.thm4](p2m:theorem/{tid(4)}): [sketch](p2m:sketch/{sid(4)})"))
        self.assertTrue(b[2].startswith("Disproved [Foo.thm5]"))
        for path, body, retry in self.posts:
            self.assertEqual(path, f"/missions/{MID}/comments")
            self.assertEqual(body["tags"], [])
            self.assertFalse(retry)  # a retried POST could double-post
        registered = [e for e in self.m.ledger() if e["event"] == "registered"]
        self.assertEqual([e["submission_id"] for e in registered], [sid(1), sid(4), sid(5)])

    def test_followup_acceptance_counts_once(self):
        self.earlier_run("20261201-000000", {**self.result(1), "status": "PENDING"})
        self.earlier_run("20261202-000000", {"event": "followup", **self.result(1)})
        self.m.ledger_append({"event": "followup", **self.result(1)})
        self.assertEqual(self.run_register()["posted"], [sid(1)])
        self.assertEqual(len(self.posts), 1)

    def test_skips_proofs_linked_by_reference(self):
        self.earlier_run("20261201-000000", self.result(1), self.result(2))
        self.comments = [{"body_md": "anything", "references": [{"type": "solution", "id": sid(1)}]}]
        out = self.run_register()
        self.assertEqual(out["posted"], [sid(2)])
        self.assertEqual(out["already_listed"], 1)

    def test_skips_proofs_linked_only_in_text(self):
        # If the API does not turn p2m: links into references, the text still counts.
        self.earlier_run("20261201-000000", self.result(1), self.result(2))
        self.comments = [{"body_md": f"Proved [x](p2m:theorem/{tid(2)}): [solution](p2m:solution/{sid(2)})",
                          "references": [{"type": "theorem", "id": tid(2)}]}]
        self.assertEqual(self.run_register()["posted"], [sid(1)])

    def test_rerun_is_harmless(self):
        self.earlier_run("20261201-000000", self.result(1), self.result(2))
        self.run_register()
        # The discussion now holds what was posted (as text only, no parsed references).
        self.comments = [{"body_md": b, "references": []} for b in self.bodies()]
        out = self.run_register()
        self.assertEqual(out["posted"], [])
        self.assertEqual(out["already_listed"], 2)
        self.assertEqual(len(self.posts), 2)

    def test_reads_every_page_of_the_discussion(self):
        self.earlier_run("20261201-000000", self.result(1))
        self.comments = [{"body_md": "noise", "references": []}] * 250 + \
                        [{"body_md": f"[solution](p2m:solution/{sid(1)})", "references": []}]
        self.assertEqual(self.run_register()["posted"], [])

    def test_cap_and_backlog(self):
        n = self.m.MAX_REGISTRY_POSTS_PER_RUN + 3
        self.earlier_run("20261201-000000", *[self.result(i) for i in range(1, n + 1)])
        out = self.run_register()
        self.assertEqual(len(out["posted"]), self.m.MAX_REGISTRY_POSTS_PER_RUN)
        self.assertEqual(out["posted"][0], sid(1))  # oldest first
        self.assertEqual(out["left_for_next_run"], 3)

    def test_limit_flag(self):
        self.earlier_run("20261201-000000", *[self.result(i) for i in range(1, 5)])
        out = self.run_register(limit=1)
        self.assertEqual(out["posted"], [sid(1)])
        self.assertEqual(out["left_for_next_run"], 3)
        # --limit can lower the cap, never raise it.
        self.posts.clear()
        self.comments = []
        self.earlier_run("20261202-000000", *[self.result(i) for i in range(10, 30)])
        out = self.run_register(limit=99)
        self.assertEqual(len(self.posts), self.m.MAX_REGISTRY_POSTS_PER_RUN)

    def test_only_flag(self):
        self.earlier_run("20261201-000000", self.result(1), self.result(2), self.result(3))
        out = self.run_register(only=[sid(2), "not-a-real-id"])
        self.assertEqual(out["posted"], [sid(2)])

    def test_unreadable_mission_posts_nothing(self):
        self.earlier_run("20261201-000000", self.result(1))
        self.comments_error = RuntimeError("GET -> HTTP 404: mission not found")
        out = self.run_register()
        self.assertEqual(out["status"], "failed")
        self.assertEqual(self.posts, [])
        self.assertTrue(any(e["event"] == "register_failed" for e in self.m.ledger()))

    def test_one_failed_post_does_not_stop_the_rest(self):
        self.earlier_run("20261201-000000", self.result(1), self.result(2))
        self.post_error_for = {sid(1)}
        out = self.run_register()
        self.assertEqual(out["posted"], [sid(2)])
        self.assertEqual([f["submission_id"] for f in out["failed"]], [sid(1)])

    def test_brackets_in_name_cannot_break_the_link(self):
        self.earlier_run("20261201-000000", self.result(1, name="Foo.bar[x](evil)"))
        self.run_register()
        self.assertTrue(self.bodies()[0].startswith(f"Proved [Foo.bar(x)(evil)](p2m:theorem/{tid(1)})"))

    def test_cli_parses_flags(self):
        import sys
        argv = sys.argv
        try:
            sys.argv = ["p2m", "register", "--limit", "1", "--only", sid(1), sid(2)]
            seen = {}
            self.m.cmd_register = lambda api, cfg, args: seen.update(limit=args.limit, only=args.only)
            self.m.Api = lambda *a, **k: None
            self.m.load_config = lambda: self.cfg
            try:
                self.m.main()
            except SystemExit:
                pass
        finally:
            sys.argv = argv
        self.assertEqual(seen, {"limit": 1, "only": [sid(1), sid(2)]})


if __name__ == "__main__":
    unittest.main()
