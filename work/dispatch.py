"""self-direction is a dispatcher, not a loop that waits for tickets.

an org that only answers what it is handed is a help desk. this decides what gets worked on
next, and it refuses with a reason when the honest answer is "nothing". the refusals are the
design: `nothing_ready` is the common, quiet answer, and `kind_unregistered` exists because a
task whose kind has no evidence rule can never be marked done, so handing it out manufactures
work that cannot finish.

work is addressed by capability, not by name. a card names the slice it needs and any live
seat holding that slice may pick it up, which is why a seat being idle, paused or dead stops
the holder rather than the work.
"""

from __future__ import annotations

from core.db import Store, loads, now
from core.errors import NotAllowed, ValidationError
from work import routing
from work.evidence import KIND_EVIDENCE

LEASE_MS = 15 * 60 * 1000


def capability_of(task: dict) -> str:
    """what a card needs, from the card itself: its declared slice, else its kind, else its
    first required skill. empty means any live seat may take it."""
    payload = task.get("payload") or {}
    if payload.get("slice"):
        return str(payload["slice"])
    skills = task.get("required_skills") or payload.get("required_skills") or []
    if skills:
        return str(sorted(skills)[0])
    return ""


def kind_of(task: dict) -> str:
    payload = task.get("payload") or {}
    return str(payload.get("kind") or "")


def next_assignment(candidates: list[dict], seats: list[dict], leased: set[str],
                    registered: tuple[str, ...] | set[str] = tuple(KIND_EVIDENCE),
                    homes: dict[str, str] | None = None,
                    surface_homes: dict[str, str] | None = None,
                    coordinator: str = "") -> dict:
    """the pure decision. highest priority first, then the ladder in `work/routing.py`, so the
    order is stable and reviewable rather than arbitrary.

    `homes` maps a seat to the department it sits in and `surface_homes` a card to the
    department that owns the surface it touches, which is what lets the ladder prefer the
    department that owns the work over a seat that merely could do it."""
    known = set(registered)
    ready = [task for task in candidates if task["id"] not in leased]
    if not ready:
        return {"ok": False, "why": "nothing_ready"}
    dispatchable = [task for task in ready if not kind_of(task) or kind_of(task) in known]
    if not dispatchable:
        return {"ok": False, "why": "kind_unregistered",
                "kinds": sorted({kind_of(task) for task in ready if kind_of(task)})}
    ordered = sorted(dispatchable, key=lambda task: (-int(task.get("priority") or 0), task["id"]))
    saw_seat = False
    asked: list[dict] = []
    for task in ordered:
        wanted = capability_of(task)
        outcome = routing.route(
            wanted, seats, kind=kind_of(task), homes=homes or {},
            surface_home=(surface_homes or {}).get(task["id"], ""), coordinator=coordinator)
        if not outcome["ok"]:
            # a card nobody can hold is not skipped quietly: the ask is collected and returned,
            # so a tick that dispatches nothing still says which work needs a person
            asked.append({"task_id": task["id"], "capability": wanted,
                          "why": outcome["why"], "ask": outcome["ask"]})
            continue
        saw_seat = True
        return {"ok": True, "seat": outcome["seat"], "task_id": task["id"],
                "capability": wanted, "kind": kind_of(task), "lease_ms": LEASE_MS,
                "rung": outcome["rung"], "because": outcome["because"],
                "exact": outcome["exact"]}
    if not saw_seat and asked:
        return {"ok": False, "why": "needs_a_person", "asks": asked,
                "rung": routing.PERSON, "needs_person": True,
                "because": asked[0]["ask"]}
    return {"ok": False, "why": "no_seat_for_slice" if not saw_seat else "all_seats_leased"}


class DispatchService:
    def __init__(self, store: Store, kanban=None, custody=None, seats=None, crews=None):
        self.store = store
        self.kanban = kanban
        self.custody = custody
        self.seats = seats
        self.crews = crews

    def _candidates(self, team_id: str) -> list[dict]:
        rows = self.store.query(
            """select * from tasks where team_id = ? and column_name = 'ready'
               order by priority desc, id""", (team_id,))
        return [{"id": row["id"], "priority": int(row["priority"] or 0),
                 "payload": loads(row["payload"], {}) or {}} for row in rows]

    def _seats(self, team_id: str) -> list[dict]:
        rows = self.store.query(
            """select id, name, role, skills, seat_state from agents
               where team_id = ? and seat_state = 'live'""", (team_id,))
        return [{"id": row["id"], "role": row["role"], "skills": loads(row["skills"], []),
                 "state": row["seat_state"]} for row in rows]

    def _homes(self, team_id: str) -> dict[str, str]:
        """which department each seat sits in, as the ladder reads it."""
        rows = self.store.query(
            """select m.agent_id, m.department_id from department_members m
               join departments d on d.id = m.department_id where d.team_id = ?""", (team_id,))
        return {row["agent_id"]: row["department_id"] for row in rows}

    def _surface_homes(self, team_id: str, candidates: list[dict]) -> dict[str, str]:
        """the department that owns the surface each card touches, when the card names one."""
        names = {str((card.get("payload") or {}).get("surface") or "") for card in candidates}
        names.discard("")
        if not names:
            return {}
        rows = self.store.query(
            """select name, owner_department_id from org_surfaces where team_id = ?""", (team_id,))
        owners = {row["name"]: row["owner_department_id"] for row in rows}
        return {card["id"]: owners.get(str((card.get("payload") or {}).get("surface") or ""), "")
                for card in candidates}

    def _coordinator(self, team_id: str) -> str:
        """who a no-fit ask goes to: the crew's own coordinator when it has one."""
        row = self.store.one(
            "select coordinator_agent_id from departments where team_id = ? "
            "and coordinator_agent_id != '' order by created_date limit 1", (team_id,))
        return row["coordinator_agent_id"] if row else ""

    def next(self, team_id: str, claim: bool = True) -> dict:
        """decide, then hold the card so two ticks cannot hand out the same work."""
        leased = {row["id"] for row in self.store.query(
            "select id from tasks where team_id = ? and lease_holder != ''", (team_id,))}
        candidates = self._candidates(team_id)
        outcome = next_assignment(candidates, self._seats(team_id), leased,
                                  homes=self._homes(team_id),
                                  surface_homes=self._surface_homes(team_id, candidates),
                                  coordinator=self._coordinator(team_id))
        if not outcome["ok"]:
            return outcome
        if not claim:
            return outcome
        if self.custody is None:
            raise ValidationError("a dispatch that claims needs custody")
        # the seat has to be live at the moment of the claim, not a moment earlier
        if self.seats is not None:
            allowed = self.seats.check(outcome["seat"])
            if not allowed["allowed"]:
                raise NotAllowed(f"seat is {allowed['reason']}")
        self.custody.claim(outcome["task_id"], outcome["seat"], ttl=LEASE_MS / 1000.0)
        return {**outcome, "claimed": True, "at": now()}
