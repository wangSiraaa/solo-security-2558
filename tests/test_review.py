"""Deadline-review seat behavior tests.

Every check spawns a fresh CLI process against a temp state directory and pins
the clock with ``ANON_STATION_NOW``.  The review seat has its own key, its own
notice, case-scoped commissions and a per-case git side tree.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

# Fixed clock, mirroring deadline_review_demo.py.
T_OPEN = 1000
T_DEADLINE = 2000
T_OUTAGE_START, T_OUTAGE_END = 1400, 1800
T_OBJECT = 1900
T_DECIDE = 1903
T_SIGNOFF = 2200


class ReviewSeatTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.state = self.root / "state"
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = str(ROOT)
        self.env.pop("ANON_STATION_NOW", None)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def cli(self, command: str, *args: Any, now: int = T_OPEN, expected: int | None = None):
        env = self.env.copy()
        env["ANON_STATION_NOW"] = str(now)
        proc = subprocess.run(
            [sys.executable, "-m", "anon_station", command, "--state", str(self.state),
             *[str(a) for a in args]],
            cwd=ROOT, env=env, text=True, capture_output=True,
        )
        payload = json.loads(proc.stdout)
        if expected is not None:
            self.assertEqual(proc.returncode, expected, payload)
        else:
            self.assertEqual(proc.returncode, 0, payload)
        return payload

    def init_cabinet(self, slots: int = 2) -> None:
        self.cli("init", "--slots", str(slots), "--reservation-ttl", "100000",
                 "--partial-ttl", "100000", "--witness-ttl", "100000")

    def publish_notice(self) -> None:
        notice = self.cli(
            "review-notice",
            "--deadline-at", T_DEADLINE,
            "--outage-starts-at", T_OUTAGE_START,
            "--outage-ends-at", T_OUTAGE_END,
            "--objection-opens-at", T_OUTAGE_END,
            "--objection-closes-at", 3000,
        )
        self.assertEqual(notice["notice"]["deadline_at"], T_DEADLINE)

    def open_order(self, name: str, channel: str, segments: int, now: int = T_OPEN):
        witness = self.root / f"w-{name}.json"
        ticket = self.root / f"t-{name}.json"
        self.cli("roundtrip", "--channel", channel, "--out", witness, now=now)
        ask = self.cli("ask", "--witness", witness, "--segments", str(segments),
                       "--ticket-out", ticket, now=now)
        return ask["rid"], witness, ticket

    def case_credentials(self, rid: str, ticket: Path, name: str, now: int = T_OBJECT):
        self.cli("review-object", "--ticket-file", ticket, now=now)
        commission = self.root / f"c-{name}.json"
        self.cli("review-commission", "--rid", rid, "--out", commission, now=now + 1)
        return commission

    # ------------------------------------------------------------------
    # Case A: all segments arrived before the deadline, signed off next day.
    # ------------------------------------------------------------------
    def test_case_a_complete_by_deadline_is_admitted_via_r1(self) -> None:
        self.init_cabinet()
        self.publish_notice()
        rid, witness, ticket = self.open_order("a", "old-line", 3)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "0", "--data", "A0;", now=1100)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "1", "--data", "A1;", now=1200)
        new_witness = self.root / "w-a-new.json"
        self.cli("roundtrip", "--channel", "new-line", "--out", new_witness, now=1350)
        self.cli("migrate", "--ticket-file", ticket, "--witness", new_witness, now=1360)
        self.cli("write", "--ticket-file", ticket, "--witness", new_witness,
                 "--index", "2", "--data", "A2", now=1390)
        seal = self.cli("review-seal", "--rid", rid, now=1500)
        self.assertEqual(seal["seal"]["git"]["ref"], f"refs/cases/{rid}/seal")

        commission = self.case_credentials(rid, ticket, "a")
        bundle = self.cli("review-bundle", "--commission-file", commission, now=1902)
        self.assertTrue(bundle["seal"]["verified"])
        raw = json.dumps(bundle, ensure_ascii=False)
        self.assertNotIn("A0;", raw)
        self.assertNotIn("old-line", raw)
        self.assertNotIn("new-line", raw)
        self.assertEqual(bundle["commissioned_rid"], rid)

        decision = self.cli("review-decide", "--commission-file", commission, now=T_DECIDE)
        self.assertTrue(decision["decision"]["admissible"])
        self.assertEqual(decision["decision"]["applied_rule"], "R1_REALTIME_COMPLETE")
        # Idempotent: deciding again creates no second decision record.
        again = self.cli("review-decide", "--commission-file", commission, now=T_DECIDE)
        self.assertTrue(again["idempotent"])

        restore = self.cli("review-restore", "--commission-file", commission, now=1904)
        self.assertFalse(restore["idempotent"])
        self.assertTrue(
            self.cli("review-restore", "--commission-file", commission, now=1904)["idempotent"]
        )
        receipt = self.cli("deliver", "--ticket-file", ticket,
                           "--signoff", "next-day signoff", now=T_SIGNOFF)
        self.assertEqual(receipt["artifact"]["assembled"], "A0;A1;A2")
        self.assertEqual(receipt["artifact"]["delivered_at"], T_SIGNOFF)
        self.assertEqual(
            receipt["artifact"]["review_admission"]["applied_rule"], "R1_REALTIME_COMPLETE"
        )

    # ------------------------------------------------------------------
    # Case B: only half the segments existed at the deadline.
    # ------------------------------------------------------------------
    def test_case_b_half_item_is_denied_even_with_valid_seal(self) -> None:
        self.init_cabinet()
        self.publish_notice()
        rid, witness, ticket = self.open_order("b", "b-line", 2, now=1100)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "0", "--data", "B0;", now=1300)
        self.cli("review-seal", "--rid", rid, now=1500)
        # Missing segment only arrives after the deadline.
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "1", "--data", "B1", now=2100)
        commission = self.case_credentials(rid, ticket, "b", now=2200)
        decision = self.cli("review-decide", "--commission-file", commission, now=2202)
        self.assertFalse(decision["decision"]["admissible"])
        self.assertTrue(decision["evaluation"]["only_half_arrived_by_deadline"])
        self.assertTrue(decision["evaluation"]["verified_in_house_seal"])
        self.assertIsNone(decision["decision"]["applied_rule"])
        denied = self.cli("review-restore", "--commission-file", commission,
                          now=2203, expected=10)
        self.assertEqual(denied["code"], "REVIEW_RULE_CONFLICT")

    # ------------------------------------------------------------------
    # R2: post-outage re-registration ratified via the in-house seal.
    # ------------------------------------------------------------------
    def test_r2_retroactive_admission_via_verified_seal(self) -> None:
        self.init_cabinet()
        self.publish_notice()
        rid, witness, ticket = self.open_order("r2", "r2-line", 2, now=1100)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "0", "--data", "R0;", now=1200)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "1", "--data", "R1", now=1390)
        self.cli("review-seal", "--rid", rid, now=1500)

        cabinet_path = self.state / "cabinet.json"
        cabinet = json.loads(cabinet_path.read_text(encoding="utf-8"))
        order = cabinet["orders"][rid]
        order["segments"]["1"]["received_at"] = 2100
        order["segments"]["1"]["received_iso"] = "1970-01-01T00:35:00Z"
        order.setdefault("review", {})["reregistered_after_outage"] = {
            "indexes": [1], "rebuilt_at": 2100,
            "reason": "live log rebuilt after reconnection",
        }
        cabinet_path.write_text(json.dumps(cabinet, sort_keys=True, indent=2))

        commission = self.case_credentials(rid, ticket, "r2", now=1900)
        decision = self.cli("review-decide", "--commission-file", commission, now=1903)
        self.assertTrue(decision["decision"]["admissible"])
        self.assertEqual(decision["decision"]["applied_rule"], "R2_SEALED_RETROACTIVE")
        self.assertTrue(decision["evaluation"]["late_arrivals_are_post_outage_reregistrations"])

    # ------------------------------------------------------------------
    # A genuinely late last segment cannot be rescued by an earlier seal.
    # ------------------------------------------------------------------
    def test_moving_last_segment_after_deadline_revokes_admission(self) -> None:
        self.init_cabinet(slots=1)
        self.publish_notice()
        rid, witness, ticket = self.open_order("ctl", "ctl-line", 2, now=1100)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "0", "--data", "C0;", now=1200)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "1", "--data", "C1", now=1390)
        self.cli("review-seal", "--rid", rid, now=1500)
        commission = self.case_credentials(rid, ticket, "ctl", now=1900)
        first = self.cli("review-decide", "--commission-file", commission, now=1903)
        self.assertEqual(first["decision"]["applied_rule"], "R1_REALTIME_COMPLETE")

        cabinet_path = self.state / "cabinet.json"
        cabinet = json.loads(cabinet_path.read_text(encoding="utf-8"))
        order = cabinet["orders"][rid]
        order["segments"]["1"]["received_at"] = 2100
        order["segments"]["1"]["received_iso"] = "1970-01-01T00:35:00Z"
        order["state"] = "writing"
        order.pop("completed_at", None)
        order.pop("completed_iso", None)
        order.setdefault("review", {}).pop("decision", None)
        cabinet_path.write_text(json.dumps(cabinet, sort_keys=True, indent=2))

        late = self.cli("review-decide", "--commission-file", commission, now=1904)
        self.assertFalse(late["decision"]["admissible"])
        self.assertIsNone(late["decision"]["applied_rule"])
        self.assertFalse(late["evaluation"]["late_arrivals_are_post_outage_reregistrations"])

    # ------------------------------------------------------------------
    # Standing and scope: forged, unscoped and out-of-window attempts fail.
    # ------------------------------------------------------------------
    def test_forged_and_unscoped_commissions_are_rejected(self) -> None:
        from anon_station.security import sign_token

        self.init_cabinet()
        self.publish_notice()
        rid, _, ticket = self.open_order("x", "x-line", 1, now=1100)
        self.cli("review-object", "--ticket-file", ticket, now=T_OBJECT)
        self.cli("review-commission", "--rid", rid,
                 "--out", self.root / "c-x.json", now=1901)

        forged = sign_token(
            {"typ": "review_commission", "rid": rid, "iat": 1901, "scope": "single_case"},
            b"wrong-key",
        )
        self.assertEqual(
            self.cli("review-bundle", "--commission", forged, now=1902, expected=4)["code"],
            "INVALID_TOKEN",
        )
        self.assertEqual(
            self.cli("review-commission", "--rid", "RSV-NOCASE",
                     now=1901, expected=9)["code"],
            "REVIEW_UNAUTHORIZED",
        )
        # Objection outside the granted window.
        self.assertEqual(
            self.cli("review-object", "--ticket-file", ticket,
                     now=9000, expected=10)["code"],
            "REVIEW_RULE_CONFLICT",
        )

    def test_commission_is_scoped_to_one_case_only(self) -> None:
        self.init_cabinet()
        self.publish_notice()
        rid_a, _, ticket_a = self.open_order("a", "a-line", 1, now=1100)
        rid_b, _, ticket_b = self.open_order("b", "b-line", 1, now=1101)
        commission_a = self.case_credentials(rid_a, ticket_a, "a")
        self.case_credentials(rid_b, ticket_b, "b")
        bundle = self.cli("review-bundle", "--commission-file", commission_a, now=1902)
        self.assertEqual(bundle["commissioned_rid"], rid_a)
        raw = json.dumps(bundle, ensure_ascii=False)
        self.assertNotIn(rid_b, raw)

    # ------------------------------------------------------------------
    # The git side tree keeps an append-only, redacted, verifiable history.
    # ------------------------------------------------------------------
    def test_git_side_tree_pins_redacted_seals(self) -> None:
        self.init_cabinet()
        self.publish_notice()
        rid, witness, ticket = self.open_order("g", "g-line", 1, now=1100)
        self.cli("write", "--ticket-file", ticket, "--witness", witness,
                 "--index", "0", "--data", "secret-body", now=1200)
        self.cli("review-seal", "--rid", rid, now=1500)
        self.cli("review-seal", "--rid", rid, now=1501)
        repo = self.state / "review" / "evidence.git"
        ref = f"refs/cases/{rid}/seal"
        env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1"}
        log = subprocess.run(["git", f"--git-dir={repo}", "log", "--oneline", ref],
                             text=True, capture_output=True, env=env)
        self.assertEqual(log.returncode, 0)
        self.assertEqual(len(log.stdout.strip().splitlines()), 2)
        ls = subprocess.run(["git", f"--git-dir={repo}", "ls-tree", "-r", ref],
                            text=True, capture_output=True, env=env)
        self.assertNotIn("secret-body", ls.stdout)


if __name__ == "__main__":
    unittest.main()
