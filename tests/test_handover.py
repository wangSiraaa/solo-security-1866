from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from duty_tape.protocol import artifact_records, build_artifact, dependency_pin, seal_artifact
from duty_tape.query import QueryEndpoint
from duty_tape.receiver import RecoveryTerminal
from duty_tape.sealer import TestSealer
from duty_tape.handover import (
    AuthorizationError,
    Beat,
    CaseCarriage,
    HandoverQuery,
    LeaderRoster,
    OnsiteLink,
    OpenSlot,
    PresignedLink,
    SeatClaim,
    Station,
    VenuePlan,
    both_routes,
    build_beats,
    build_post_index,
    equivalent_role_examples,
    evaluate_onsite,
    evaluate_presigned,
    parallel_case_conflicts,
    receiver_pairs,
    receivers_by_slot,
    resolve_seat_contention,
)


# A recovered roster-style row carries the real locker number resolved through
# the receipted locker table.
def station(person_id, name, locker_id, locker_number):
    return Station(person_id=person_id, name=name, locker_id=locker_id, locker_number=locker_number)


ROSTER_ROWS = [
    {"shift": "s1", "person_id": "mo", "name": "Mo", "locker_id": "L-MO", "locker_number": "M-01"},
    {"shift": "s1", "person_id": "qi", "name": "Qi", "locker_id": "L-QI", "locker_number": "Q-02"},
    {"shift": "s2", "person_id": "yan", "name": "Yan", "locker_id": "L-YAN", "locker_number": "Y-03"},
    {"shift": "s3", "person_id": "chu", "name": "Chu", "locker_id": "L-CHU", "locker_number": "C-04"},
    {"shift": "s3", "person_id": "xiang", "name": "Xiang", "locker_id": "L-XIA", "locker_number": "X-05"},
]


def make_beats(plan_slots, **kw):
    posts = build_post_index(ROSTER_ROWS)
    plan = VenuePlan(venue="本馆", slots=tuple(plan_slots))
    return build_beats(plan, posts, **kw)


class PositionAndRoleTests(unittest.TestCase):
    def test_recovers_real_posts_from_roster_and_locker_table(self):
        posts = build_post_index(ROSTER_ROWS)
        self.assertEqual(posts.resolve("Mo").locker_number, "M-01")
        self.assertEqual(posts.resolve("qi").person_id, "qi")
        self.assertIsNone(posts.resolve("Nobody"))

    def test_same_person_cannot_hold_both_roles(self):
        beat = Beat("b", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                    (station("mo", "Mo", "L-MO", "M-01"),))
        self.assertEqual(receiver_pairs(beat), [])

    def test_two_duties_cannot_come_from_same_cabinet(self):
        # Distinct locker ids but the *same real cabinet* number.
        beat = Beat("b", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                    (station("a", "A", "L1", "SAME"), station("b", "B", "L2", "SAME")))
        self.assertEqual(receiver_pairs(beat), [])

    def test_each_slot_lists_committing_pairs(self):
        beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
        ])
        view = receivers_by_slot(beats)
        self.assertEqual(view["open-1"], [{
            "people": ["Mo", "Qi"],
            "person_ids": ["mo", "qi"],
            "lockers": ["M-01", "Q-02"],
        }])

    def test_role_text_collapsing_onto_one_post_is_reported(self):
        # Tape carries role *text* for two people, but the recovered locker
        # table puts both roles on one real cabinet -> the two are equivalent.
        rows = ROSTER_ROWS + [
            {"shift": "s9", "person_id": "tw", "name": "Twin", "locker_id": "L-TW", "locker_number": "T-99"},
            {"shift": "s9", "person_id": "tw2", "name": "Twin2", "locker_id": "L-TW2", "locker_number": "T-99"},
        ]
        posts = build_post_index(rows)
        plan = VenuePlan("本馆", (
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Twin", "Twin2")),
        ))
        beats = build_beats(plan, posts,
                            claimed_roles={"open-1": (("Twin", "receiver"), ("Twin2", "supervisor"))})
        examples = equivalent_role_examples(beats)
        self.assertEqual(len(examples), 1)
        self.assertEqual(examples[0]["reason"], "same_locker")


class SharedCarrierTests(unittest.TestCase):
    def setUp(self):
        # 教学台: first beat Mo+Qi, second beat Qi+Yan. Cabinets all distinct.
        self.beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi"), allowed_categories=frozenset({"案A"})),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Qi", "Yan"), allowed_categories=frozenset({"案A"})),
        ], requested_categories={"open-1": "案A", "open-2": "案A"})

    def test_drill_can_follow_through_when_shared_carrier_present(self):
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"}),
            PresignedLink("open-2", ("Qi", "Yan"),
                          confirmed_at={"Qi": "2026-12-01T07:50:00", "Yan": "2026-12-01T08:55:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Qi"),
        ]
        onsite = [
            OnsiteLink("open-1", present=frozenset({"Mo", "Qi"})),
            OnsiteLink("open-2", present=frozenset({"Qi", "Yan"}),
                       signed_by="Qi", picked_up_by="Qi"),
        ]
        result = both_routes(self.beats, presigned=presigned, onsite=onsite)
        self.assertTrue(result["both_open_to_signed_pickup"])
        self.assertTrue(result["presigned"]["pickup_allowed"])
        self.assertTrue(result["onsite"]["pickup_allowed"])

    def test_adjacent_beats_with_no_shared_carrier_hold_at_boundary(self):
        # The recovered roster leaves only the last beat with Chu and Xiang and
        # no shared responsible person across the boundary.
        beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Chu", "Xiang")),
        ])
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"}),
            PresignedLink("open-2", ("Chu", "Xiang"),
                          confirmed_at={"Chu": "2026-12-01T07:50:00", "Xiang": "2026-12-01T07:50:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Chu"),
        ]
        result = evaluate_presigned(beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertEqual(result.keep_in_locker_slot, "open-1")
        self.assertIn("no_shared_carrier", {v["code"] for v in result.violations})

    def test_only_last_beat_may_withdraw(self):
        beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Qi", "Yan")),
        ])
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"},
                          withdrawn=True),
            PresignedLink("open-2", ("Qi", "Yan"),
                          confirmed_at={"Qi": "2026-12-01T07:50:00", "Yan": "2026-12-01T07:50:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Qi"),
        ]
        result = evaluate_presigned(beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertIn("early_withdrawal", {v["code"] for v in result.violations})


class PresignedMethodTests(unittest.TestCase):
    def setUp(self):
        self.beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Qi", "Yan")),
        ])

    def test_confirmation_must_predate_beat_start(self):
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T08:30:00", "Qi": "2026-12-01T07:50:00"}),  # Mo too late
            PresignedLink("open-2", ("Qi", "Yan"),
                          confirmed_at={"Qi": "2026-12-01T07:50:00", "Yan": "2026-12-01T07:50:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Qi"),
        ]
        result = evaluate_presigned(self.beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertIn("not_confirmed_from_start", {v["code"] for v in result.violations})

    def test_temporary_departure_voids_remaining_reservation(self):
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"},
                          departed_at={"Qi": "2026-12-01T08:30:00"}),
            PresignedLink("open-2", ("Qi", "Yan"),
                          confirmed_at={"Qi": "2026-12-01T07:50:00", "Yan": "2026-12-01T07:50:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Qi"),
        ]
        result = evaluate_presigned(self.beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertEqual(result.keep_in_locker_slot, "open-1")
        self.assertIn("departed_early", {v["code"] for v in result.violations})

    def test_backfilled_roster_cannot_fill_earlier_gap(self):
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"},
                          recorded_at="2026-12-01T09:30:00"),  # after beat ended (gap backfill)
            PresignedLink("open-2", ("Qi", "Yan"),
                          confirmed_at={"Qi": "2026-12-01T07:50:00", "Yan": "2026-12-01T07:50:00"},
                          handed_over_at="2026-12-01T09:00:00", signed_by="Qi"),
        ]
        result = evaluate_presigned(self.beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertIn("retroactive_backfill", {v["code"] for v in result.violations})


class OnsiteMethodTests(unittest.TestCase):
    def setUp(self):
        self.beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Qi", "Yan")),
        ])

    def test_reassignment_saves_a_sudden_change_when_carrier_stays(self):
        # At the boundary Qi (already handed over) is still present, so the
        # second beat can be re-arranged to Qi + Yan on the fly.
        links = [
            OnsiteLink("open-1", present=frozenset({"Mo", "Qi"})),
            OnsiteLink("open-2", present=frozenset({"Qi", "Yan"}),
                       signed_by="Qi", picked_up_by="Yan"),
        ]
        result = evaluate_onsite(self.beats, links)
        self.assertTrue(result.pickup_allowed)

    def test_no_one_responds_at_handover_holds_at_previous_beat(self):
        links = [
            OnsiteLink("open-1", present=frozenset({"Mo", "Qi"})),
            OnsiteLink("open-2", present=frozenset({"Yan"}), signed_by=None),
        ]
        result = evaluate_onsite(self.beats, links)
        self.assertFalse(result.pickup_allowed)
        self.assertEqual(result.keep_in_locker_slot, "open-1")
        self.assertIn("no_shared_carrier", {v["code"] for v in result.violations})

    def test_offline_unsigned_beat_is_refused(self):
        links = [
            OnsiteLink("open-1", present=frozenset({"Mo", "Qi"})),
            OnsiteLink("open-2", present=frozenset({"Qi", "Yan"}),
                       signed_by=None, picked_up_by="Qi"),
        ]
        result = evaluate_onsite(self.beats, links, duty_online=False)
        self.assertFalse(result.pickup_allowed)
        self.assertIn("refuse_offline_unsigned", {v["code"] for v in result.violations})

    def test_offline_but_signed_beat_may_proceed(self):
        links = [
            OnsiteLink("open-1", present=frozenset({"Mo", "Qi"})),
            OnsiteLink("open-2", present=frozenset({"Qi", "Yan"}),
                       signed_by="Qi", picked_up_by="Qi"),
        ]
        result = evaluate_onsite(self.beats, links, duty_online=False)
        self.assertTrue(result.pickup_allowed)


class CategoryTests(unittest.TestCase):
    def test_category_not_accepted_that_night_is_not_withdrawn(self):
        beats = make_beats([
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi"), allowed_categories=frozenset({"案B"})),
        ], requested_categories={"open-1": "案A"})
        presigned = [
            PresignedLink("open-1", ("Mo", "Qi"),
                          confirmed_at={"Mo": "2026-12-01T07:50:00", "Qi": "2026-12-01T07:50:00"},
                          signed_by="Mo", withdrawn=True),
        ]
        result = evaluate_presigned(beats, presigned)
        self.assertFalse(result.pickup_allowed)
        self.assertIn("category_not_allowed", {v["code"] for v in result.violations})


class ParallelCaseTests(unittest.TestCase):
    def test_one_seat_may_hand_over_many_times(self):
        # A single carrier over two sequential (non-overlapping) windows is fine.
        a = CaseCarriage("case-1", frozenset({"Mo"}), "2026-12-01T08:00:00", "2026-12-01T09:00:00")
        b = CaseCarriage("case-2", frozenset({"Mo"}), "2026-12-01T09:00:00", "2026-12-01T10:00:00")
        self.assertEqual(parallel_case_conflicts([a, b]), [])

    def test_parallel_cases_may_not_share_a_carrier(self):
        a = CaseCarriage("case-1", frozenset({"Mo", "Qi"}), "2026-12-01T08:00:00", "2026-12-01T10:00:00")
        b = CaseCarriage("case-2", frozenset({"Qi", "Yan"}), "2026-12-01T09:00:00", "2026-12-01T11:00:00")
        conflicts = parallel_case_conflicts([a, b])
        self.assertEqual(conflicts[0]["shared_carriers"], ["Qi"])


class SeatContentionTests(unittest.TestCase):
    def test_delivered_and_unlanded_split_and_late_alternate_queues(self):
        claims = [
            SeatClaim("case-A", "seat-1", "2026-12-01T18:00:00", delivered_at="2026-12-01T18:10:00"),
            SeatClaim("case-B", "seat-1", "2026-12-01T18:05:00"),  # reserved, never landed
            SeatClaim("case-C", "seat-1", "2026-12-01T20:00:00", is_alternate=True),  # late
        ]
        result = resolve_seat_contention(claims, "seat-1")
        self.assertEqual(result["delivered"]["owner"], "case-A")
        self.assertEqual(result["not_landed"]["owner"], "case-B")
        self.assertEqual(result["alternates"][0]["case"], "case-C")
        self.assertFalse(result["alternates"][0]["seat_granted"])
        self.assertIn("case-C", result["displaced"])

    def test_alternate_takes_unlanded_slot_when_nothing_pending(self):
        claims = [
            SeatClaim("case-A", "seat-1", "2026-12-01T18:00:00", delivered_at="2026-12-01T18:10:00"),
            SeatClaim("case-C", "seat-1", "2026-12-01T20:00:00", is_alternate=True),
        ]
        result = resolve_seat_contention(claims, "seat-1")
        self.assertEqual(result["delivered"]["owner"], "case-A")
        self.assertFalse(result["alternates"][0]["seat_granted"])


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "terminal"
        self.root.mkdir(parents=True)

    def tearDown(self):
        self._td.cleanup()

    def test_only_approved_leaders_query_the_drill(self):
        roster = LeaderRoster(self.root)
        roster.authorize("Monitor Zhao")
        self.assertTrue(roster.is_authorized("Monitor Zhao"))
        with self.assertRaises(AuthorizationError):
            roster.require("Random Person")
        roster.revoke("Monitor Zhao")
        with self.assertRaises(AuthorizationError):
            roster.require("Monitor Zhao")

    def test_handover_query_gates_and_reports(self):
        # Recovered roster rows (as QueryEndpoint.duty_roster returns).
        LeaderRoster(self.root).authorize("Monitor Zhao")
        hq = HandoverQuery.__new__(HandoverQuery)
        hq.root = self.root
        hq.leaders = LeaderRoster(self.root)

        class FakeEndpoint:
            def duty_roster(self, date):
                return ROSTER_ROWS

        hq.endpoint = FakeEndpoint()
        plan = VenuePlan("本馆", (
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
        ))
        with self.assertRaises(AuthorizationError):
            hq.receivers("Random Person", "2026-12-01", plan)
        out = hq.receivers("Monitor Zhao", "2026-12-01", plan)
        self.assertEqual(out["receivers_by_slot"]["open-1"][0]["people"], ["Mo", "Qi"])


class RealTerminalDrillTests(unittest.TestCase):
    """Drive the drill from a genuinely recovered real receiving machine."""

    CONTACTS = "person_id,name,abbr\nmo,Mo,M\nqi,Qi,Q\nyan,Yan,Y\nchu,Chu,C\nxiang,Xiang,X\n"
    LOCKERS = "locker_id,locker_number\nL1,M-01\nL2,Q-02\nL3,Y-03\nL4,C-04\nL5,X-05\n"
    # Chu and Xiang carry *distinct* locker ids that resolve to one real cabinet.
    LOCKERS_SHARED = (
        "locker_id,locker_number\nL1,M-01\nL2,Q-02\nL3,Y-03\nL4,C-04\nL5,C-04\n"
    )

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "terminal"
        self.sealer = TestSealer()
        self.now = "2026-12-01T08:00:00+00:00"

    def tearDown(self):
        self._td.cleanup()

    def _feed(self, duty_body, lockers_body=None):
        contacts = build_artifact(batch="B-DRILL", kind="contacts", generation=1,
                                  body=self.CONTACTS, issued_at=self.now)
        lockers = build_artifact(batch="B-DRILL", kind="lockers", generation=1,
                                 body=lockers_body or self.LOCKERS, issued_at=self.now)
        duty = build_artifact(batch="B-DRILL", kind="duty", generation=1,
                              body=duty_body, issued_at=self.now,
                              dependencies=[dependency_pin(lockers)])
        for art in (contacts, lockers, duty):
            seal_artifact(art, self.sealer)
        term = RecoveryTerminal(self.root, sealer=self.sealer, clock=lambda: self.now)
        blob = "".join(
            "\n".join(json.dumps(r) for r in artifact_records(art)) + "\n"
            for art in (contacts, lockers, duty)
        ).encode()
        result = term.feed_bytes(blob)
        self.assertFalse(result["rejected"], result["rejected"])

    def test_true_posts_drive_receivers_and_equivalent_example(self):
        # Two slots. At open-1 the role *text* names Mo/Qi (distinct cabinets,
        # fine). At open-2 the text names Chu/Xiang, but the recovered locker
        # table resolves their two distinct locker ids to ONE real cabinet
        # C-04 -> the two roles are equivalent and cannot open the category.
        self._feed(
            "date,shift,person_id,locker_id\n"
            "2026-12-01,open-1,mo,L1\n"
            "2026-12-01,open-1,qi,L2\n"
            "2026-12-01,open-2,chu,L4\n"
            "2026-12-01,open-2,xiang,L5\n",
            lockers_body=self.LOCKERS_SHARED,
        )
        LeaderRoster(self.root).authorize("Monitor Zhao")
        hq = HandoverQuery(self.root)
        plan = VenuePlan("本馆", (
            OpenSlot("open-1", "2026-12-01T08:00:00", "2026-12-01T09:00:00",
                     candidates=("Mo", "Qi")),
            OpenSlot("open-2", "2026-12-01T09:00:00", "2026-12-01T10:00:00",
                     candidates=("Chu", "Xiang")),
        ))
        out = hq.receivers(
            "Monitor Zhao", "2026-12-01", plan,
            claimed_roles={
                "open-1": (("Mo", "receiver"), ("Qi", "supervisor")),
                "open-2": (("Chu", "receiver"), ("Xiang", "supervisor")),
            },
        )
        self.assertEqual(out["receivers_by_slot"]["open-1"][0]["people"], ["Mo", "Qi"])
        # Both roles land on one real cabinet: no valid pair, and reported.
        self.assertEqual(out["receivers_by_slot"]["open-2"], [])
        self.assertEqual(out["equivalent_role_examples"][0]["slot"], "open-2")
        self.assertEqual(out["equivalent_role_examples"][0]["reason"], "same_locker")

    def test_ordinary_query_entrypoint_is_unchanged(self):
        self._feed(
            "date,shift,person_id,locker_id\n"
            "2026-12-01,open-1,mo,L1\n"
        )
        # The existing query surface works without any leader authorization.
        q = QueryEndpoint(self.root)
        person = q.person("Mo", "2026-12-01")
        self.assertEqual(person["locker_number"], "M-01")
        self.assertFalse(LeaderRoster(self.root).leaders())


class HandoverCliTest(unittest.TestCase):
    def test_authorize_then_receivers_cli(self):
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "state"
            tape = Path(td) / "vol.jsonl"
            base = [sys.executable, "-m", "duty_tape", "--root", str(root)]

            def run(*argv):
                proc = subprocess.run(base + list(argv), cwd=workspace,
                                      text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                return json.loads(proc.stdout)

            contacts = Path(td) / "contacts.csv"
            contacts.write_text("person_id,name,abbr\nmo,Mo,M\nqi,Qi,Q\n", encoding="utf-8")
            lockers = Path(td) / "lockers.csv"
            lockers.write_text("locker_id,locker_number\nL1,M-01\nL2,Q-02\n", encoding="utf-8")
            duty = Path(td) / "duty.csv"
            duty.write_text(
                "date,shift,person_id,locker_id\n"
                "2026-12-01,open-1,mo,L1\n"
                "2026-12-01,open-1,qi,L2\n",
                encoding="utf-8",
            )
            run("issue", "--batch", "B-CLI", "--contacts", f"{contacts}:1",
                "--lockers", f"{lockers}:1", "--duty", f"{duty}:1", "--out", str(tape))
            run("feed", "--tape", str(tape))

            # Without authorization the gated query fails with a clean error.
            proc = subprocess.run(
                base + ["handover-receivers", "--leader", "Outsider", "--date", "2026-12-01",
                        "--slot", "open-1,2026-12-01T08:00:00,2026-12-01T09:00:00,Mo|Qi"],
                cwd=workspace, text=True, capture_output=True, check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("not an approved shift leader", proc.stdout)

            run("authorize-leader", "Monitor Zhao")
            out = run("handover-receivers", "--leader", "Monitor Zhao", "--date", "2026-12-01",
                      "--slot", "open-1,2026-12-01T08:00:00,2026-12-01T09:00:00,Mo|Qi")
            self.assertEqual(out["receivers_by_slot"]["open-1"][0]["people"], ["Mo", "Qi"])

            # Ordinary duty lookup still uses the normal entry and is not gated.
            person = run("query", "person", "Mo", "--date", "2026-12-01")
            self.assertEqual(person["locker_number"], "M-01")


if __name__ == "__main__":
    unittest.main()
