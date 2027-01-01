"""who does the work, and what happens when nobody exactly fits.

five promises under test:
  the ladder is data, in one order, and a person is its last rung
  a closer fit always beats a further one, and ties break the same way twice
  a seat that cannot hold the work is never offered it, however well it fits otherwise
  when nobody fits, the answer is a person and a written ask, never silence
  the sweep names every card, lane and capability with no owner
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import base  # noqa: F401
from base import AppCase

from core.db import now
from work import routing
from work.dispatch import next_assignment


class LadderTests(unittest.TestCase):
    def test_the_ladder_is_data_and_a_person_is_its_last_rung(self):
        self.assertEqual(routing.RUNGS[-1], routing.PERSON)
        self.assertEqual([rung for rung, _ in routing.LADDER],
                         ["exact_role", "home_department", "skill", "capable_kind", "nearest"])
        for rung, means in routing.LADDER:
            self.assertTrue(means, rung)

    def test_a_closer_rung_always_wins(self):
        seats = [
            {"id": "s1", "role": "doer", "skills": [], "state": "live"},
            {"id": "s2", "role": "writer", "skills": ["code"], "state": "live"},
            {"id": "s3", "role": "writer", "skills": [], "state": "live"},
        ]
        answer = routing.route("code", seats)
        self.assertEqual(answer["rung"], "skill")
        self.assertEqual(answer["seat"], "s2")
        self.assertFalse(answer["exact"])

    def test_the_owning_department_beats_a_seat_that_merely_names_the_skill(self):
        seats = [{"id": "s1", "role": "writer", "skills": ["code"], "state": "live"},
                 {"id": "s2", "role": "writer", "skills": [], "state": "live"}]
        answer = routing.route("code", seats, homes={"s2": "dept_x"}, surface_home="dept_x")
        self.assertEqual((answer["seat"], answer["rung"]), ("s2", "home_department"))

    def test_a_tie_breaks_on_the_lowest_id_not_on_list_order(self):
        seats = [{"id": "s9", "role": "doer", "skills": [], "state": "live"},
                 {"id": "s2", "role": "doer", "skills": [], "state": "live"}]
        self.assertEqual(routing.route("doer", seats)["seat"], "s2")
        self.assertEqual(routing.route("doer", list(reversed(seats)))["seat"], "s2")

    def test_a_frozen_seat_is_never_a_candidate(self):
        seats = [{"id": "s1", "role": "doer", "skills": [], "state": "frozen"},
                 {"id": "s2", "role": "writer", "skills": ["doer"], "state": "live"}]
        self.assertEqual(routing.route("doer", seats)["seat"], "s2")

    def test_a_seat_off_call_is_never_a_candidate(self):
        seats = [{"id": "s1", "role": "doer", "skills": [], "state": "live", "on_call": False}]
        answer = routing.route("doer", seats)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["why"], "no_live_seat")

    def test_nobody_fits_answers_with_a_person_and_a_written_ask(self):
        answer = routing.route("legal", [{"id": "s1", "role": "doer", "skills": ["code"],
                                         "state": "live"}], coordinator="agent_lead")
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["rung"], routing.PERSON)
        self.assertTrue(answer["needs_person"])
        self.assertEqual(answer["why"], "no_seat_declares_the_capability")
        self.assertEqual(answer["coordinator"], "agent_lead")
        for phrase in ("legal", "staff a seat", "widen", "drop the card"):
            self.assertIn(phrase, answer["ask"])

    def test_a_crew_with_no_live_seat_says_that_instead(self):
        answer = routing.route("legal", [{"id": "s1", "role": "legal", "state": "burned"}])
        self.assertEqual(answer["why"], "no_live_seat")


class SweepTests(unittest.TestCase):
    def test_every_unowned_thing_is_named_one_by_one(self):
        report = routing.gaps(
            cards=[{"id": "t1", "column": "ready", "assignee_agent_id": "",
                    "capability": "code", "title": "the unowned card"},
                   {"id": "t2", "column": "ready", "assignee_agent_id": "a1",
                    "capability": "legal"},
                   {"id": "t3", "column": "done", "assignee_agent_id": ""}],
            seats=[{"id": "a1", "role": "doer", "skills": ["code"], "state": "live"}],
            parts=[{"id": "p1", "parent_id": "t1", "assignee_agent_id": ""}],
            joins=[{"id": "j1", "status": "open", "deadline_at": 100, "missing": ["lane_b"]}],
            at=200)
        kinds = sorted(orphan["kind"] for orphan in report["orphans"])
        self.assertEqual(kinds, ["capability_no_seat", "silent_lane", "unassigned_card",
                                 "unowned_part"])
        self.assertFalse(report["clean"])
        self.assertEqual(report["count"], 4)
        # a card is named by its title as well as its id: an id alone is not something a person
        # reading the sweep can act on
        card = [o for o in report["orphans"] if o["kind"] == "unassigned_card"][0]
        self.assertEqual(card["title"], "the unowned card")

    def test_a_done_card_is_not_an_orphan(self):
        report = routing.gaps([{"id": "t3", "column": "done", "assignee_agent_id": ""}], [])
        self.assertTrue(report["clean"])

    def test_the_report_carries_the_ladder_so_a_gap_shows_what_was_tried(self):
        report = routing.gaps([], [])
        self.assertEqual([rung["rung"] for rung in report["ladder"]], list(routing.RUNGS))


class DispatchTests(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = self.crew("shop")

    def card(self, capability: str, surface: str = "") -> dict:
        payload = {"slice": capability}
        if surface:
            payload["surface"] = surface
        return self.kanban.create_task(self.team["id"], "work", column="ready", payload=payload)

    def test_a_dispatch_says_which_rung_answered(self):
        agent = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        self.card("code")
        outcome = self.app.dispatch.next(self.team["id"], claim=False)
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["seat"], agent["id"])
        self.assertEqual(outcome["rung"], "skill")
        self.assertIn("skill", outcome["because"])

    def test_a_card_nobody_can_hold_asks_a_person_instead_of_vanishing(self):
        self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        self.card("legal")
        outcome = self.app.dispatch.next(self.team["id"], claim=False)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["why"], "needs_a_person")
        self.assertTrue(outcome["needs_person"])
        self.assertIn("legal", outcome["asks"][0]["ask"])

    def test_the_department_that_owns_the_surface_gets_the_work(self):
        first = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        second = self.agent(self.team["id"], "okafor", role="doer", skills=["code"])
        dept = self.app.departments.create(self.team["id"], "payments", members=[second["id"]])
        self.app.axis.register_surface(self.team["id"], "refunds", dept["id"], evidence=["run:1"])
        self.card("code", surface="refunds")
        outcome = self.app.dispatch.next(self.team["id"], claim=False)
        self.assertEqual(outcome["seat"], second["id"])
        self.assertEqual(outcome["rung"], "home_department")
        self.assertNotEqual(outcome["seat"], first["id"])


class ServiceTests(AppCase):
    def setUp(self) -> None:
        super().setUp()
        self.team = self.crew("shop")

    def test_the_ladder_reads_back_as_data(self):
        rungs = self.app.routing.ladder()
        self.assertEqual(rungs[-1]["rung"], routing.PERSON)
        self.assertEqual(len(rungs), 6)

    def test_explain_names_the_seat_it_would_pick(self):
        agent = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        answer = self.app.routing.explain(self.team["id"], capability="code")
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["seat"], agent["id"])
        self.assertEqual(answer["seats"], 1)

    def test_explain_writes_the_ask_when_nothing_fits(self):
        self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        answer = self.app.routing.explain(self.team["id"], capability="legal")
        self.assertFalse(answer["ok"])
        self.assertTrue(answer["needs_person"])

    def test_the_sweep_finds_a_ready_card_with_no_owner(self):
        # a crew with no live seat also gets a no_live_seats line now, which is the crew's fact
        # sitting above the card's
        self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        self.kanban.create_task(self.team["id"], "orphan", column="ready")
        report = self.app.routing.gaps(self.team["id"])
        self.assertEqual([orphan["kind"] for orphan in report["orphans"]], ["unassigned_card"])

    def test_the_sweep_finds_a_capability_no_seat_declares(self):
        agent = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        self.kanban.create_task(self.team["id"], "legal review", column="ready",
                                payload={"slice": "legal"}, assignee_agent_id=agent["id"])
        report = self.app.routing.gaps(self.team["id"])
        self.assertEqual([orphan["kind"] for orphan in report["orphans"]],
                         ["capability_no_seat"])
        self.assertEqual(report["orphans"][0]["capability"], "legal")

    def test_the_sweep_is_clean_when_everything_has_an_owner(self):
        agent = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        self.kanban.create_task(self.team["id"], "work", column="ready", payload={"slice": "code"},
                                assignee_agent_id=agent["id"])
        self.assertTrue(self.app.routing.gaps(self.team["id"])["clean"])

    def test_a_silent_lane_past_its_deadline_is_named(self):
        agent = self.agent(self.team["id"], "wren", role="doer", skills=["code"])
        other = self.agent(self.team["id"], "okafor", role="doer", skills=["code"])
        parent = self.kanban.create_task(self.team["id"], "fan out", column="in_progress")
        convergence = self.app.convergence.open(
            parent["id"], {"lane_a": agent["id"], "lane_b": other["id"]},
            [agent["id"], other["id"]], join="all",
            deadline_seconds=-60)
        report = self.app.routing.gaps(self.team["id"])
        kinds = [orphan["kind"] for orphan in report["orphans"]]
        self.assertIn("silent_lane", kinds)
        self.assertIn(convergence["id"], [orphan.get("id") for orphan in report["orphans"]])


class RosterTests(AppCase):
    def test_a_roster_seat_says_which_rung_answered(self):
        team = self.crew("shop")["id"]
        crew = [self.agent(team, "wren", role="doer", skills=["code"]),
                self.agent(team, "okafor", role="reviewer", skills=["review"])]
        from work import roster as formation
        out = formation.form(
            {"question": "known", "shape": "one", "parts": "coupled",
             "check": "programmatic", "stakes": "reversible", "seats": 2}, crew)
        self.assertTrue(out["staffed"], out["gaps"])
        for seat in out["seats"]:
            self.assertIn(seat["rung"], routing.RUNGS)

    def test_a_specialist_is_not_spent_on_a_seat_that_had_alternatives(self):
        # the bug the best-fit-first fill exists for: filling left to right let the only agent who
        # names "reviewer" be taken by the open doer seat, and the reviewer seat was then filled by
        # an accident. the specialist has to land in the seat that needed it.
        from work import roster as formation
        crew = [{"id": "a1", "name": "first", "role": "writer", "skills": ["reviewer"]},
                {"id": "a2", "name": "second", "role": "reviewer"}]
        out = formation.form({"question": "known", "shape": "one", "parts": "coupled",
                              "check": "programmatic", "stakes": "reversible", "seats": 2}, crew)
        seats = {seat["role"]: seat["agent"] for seat in out["seats"]}
        self.assertEqual(seats["reviewer"], "second")

    def test_a_seat_nobody_can_hold_is_a_named_gap_not_an_accident(self):
        from work import roster as formation
        crew = [{"id": "a1", "name": "wren", "role": "doer", "skills": ["code"]}]
        out = formation.form({"question": "known", "shape": "one", "parts": "coupled",
                              "check": "programmatic", "stakes": "reversible", "seats": 2}, crew)
        self.assertIn("no_agent_for_role:reviewer", out["gaps"])
        self.assertFalse(out["staffed"])


class ParkTests(AppCase):
    """the ask used to end at the http response. these are the promises that it does not now:
    the card leaves the queue, the board says why, nobody is asked twice, a crew's own blocks are
    left alone, and the card comes back on its own once a seat can hold it."""

    def setUp(self) -> None:
        super().setUp()
        self.team = self.crew("shop")
        self.tid = self.team["id"]

    def card(self, capability: str, title: str = "work") -> dict:
        return self.kanban.create_task(self.tid, title, column="ready",
                                       payload={"slice": capability})

    def test_a_card_nobody_can_hold_is_parked_with_the_ask_on_it(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        legal = self.card("legal", "legal review")
        out = self.app.routing.sweep(self.tid)
        self.assertEqual([p["task_id"] for p in out["parked"]], [legal["id"]])
        row = self.kanban.get_task(legal["id"])
        self.assertEqual(row["column"], "blocked")
        self.assertTrue(row["blocked_reason"].startswith("needs_a_person: legal"))
        self.assertIn("staff a seat", row["blocked_reason"])

    def test_a_card_somebody_can_hold_is_left_where_it_is(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        mine = self.card("code")
        out = self.app.routing.sweep(self.tid)
        self.assertEqual(out["parked"], [])
        self.assertEqual(self.kanban.get_task(mine["id"])["column"], "ready")

    def test_a_second_sweep_asks_nobody_twice(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        self.card("legal")
        self.app.routing.sweep(self.tid)
        again = self.app.routing.sweep(self.tid)
        self.assertEqual(again["parked"], [])
        self.assertEqual([o["kind"] for o in again["orphans"]], ["parked_for_person"])

    def test_a_parked_card_leaves_the_dispatch_queue(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        self.card("legal")
        self.app.routing.sweep(self.tid)
        outcome = self.app.dispatch.next(self.tid, claim=False)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["why"], "nothing_ready")

    def test_a_card_blocked_for_its_own_reason_is_not_touched(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        mine = self.kanban.create_task(self.tid, "waiting on the vendor", column="ready")
        self.kanban.move(mine["id"], "blocked", actor="owner", note="waiting on the vendor")
        with self.app.store.tx() as conn:
            conn.execute("update tasks set blocked_reason = 'waiting on the vendor' where id = ?",
                         (mine["id"],))
        self.app.routing.sweep(self.tid)
        row = self.kanban.get_task(mine["id"])
        self.assertEqual(row["column"], "blocked")
        self.assertEqual(row["blocked_reason"], "waiting on the vendor")

    def test_a_seat_that_can_hold_it_brings_the_card_back(self):
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        legal = self.card("legal")
        self.app.routing.sweep(self.tid)
        self.agent(self.tid, "okafor", role="doer", skills=["legal"])
        out = self.app.routing.sweep(self.tid)
        self.assertEqual([r["task_id"] for r in out["revived"]], [legal["id"]])
        row = self.kanban.get_task(legal["id"])
        self.assertEqual(row["column"], "ready")
        self.assertEqual(row["blocked_reason"], "")

    def test_a_crew_with_no_live_seat_parks_nothing_and_says_so_once(self):
        wren = self.agent(self.tid, "wren", role="doer", skills=["code"])
        with self.app.store.tx() as conn:
            conn.execute("update agents set seat_state = 'frozen' where id = ?", (wren["id"],))
        self.card("code")
        self.card("legal")
        out = self.app.routing.sweep(self.tid)
        self.assertEqual(out["parked"], [])
        kinds = [o["kind"] for o in out["orphans"]]
        # the crew is named once, and each card is still named: they are two different facts, and
        # a reader who saw only the crew would not know which cards are waiting on it
        self.assertEqual(kinds.count("no_live_seats"), 1)
        self.assertIn("unassigned_card", kinds)

    def test_the_crew_sweep_carries_routing_beside_custody_and_silence(self):
        from fastapi.testclient import TestClient
        from api.routes import create_api
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        self.card("legal")
        payload = TestClient(create_api(self.app)).post(f"/crews/{self.tid}/sweep").json()
        self.assertIn("silence", payload)
        self.assertIn("routing", payload)
        self.assertEqual(len(payload["routing"]["parked"]), 1)

    def test_the_park_mark_is_the_contract_not_a_word_in_the_text(self):
        # a card is revived only when it carries the mark, so a crew's own blocked card is never
        # moved by the sweep even if a seat could hold its capability
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        mine = self.card("code")
        self.kanban.move(mine["id"], "blocked", actor="owner", note="paused by hand")
        out = self.app.routing.sweep(self.tid)
        self.assertEqual(out["revived"], [])
        self.assertEqual(self.kanban.get_task(mine["id"])["column"], "blocked")


if __name__ == "__main__":
    unittest.main()
