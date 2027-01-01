"""who does the work, and what happens when nobody exactly fits.

a card names a capability. the crew is a set of seats. routing is the question between them,
and until now three places answered it differently: `work/dispatch.py` filtered a pool by
capability and took the lowest id, `work/roster.py` took a declared role, then a skill
keyword, then "anybody free", and `work/shifts.py` planned seats per channel. three answers
to one question is how work falls through the cracks: a card whose capability no seat
declares was simply never picked, and nobody was told.

so the rule lives here, once, as a ladder:

  1. exact_role       the seat's role is the role the work needs
  2. home_department  the seat sits in the department that owns the surface
  3. skill            the seat declares the capability by name
  4. capable_kind     the seat's kind may hold this kind of work at all
  5. nearest          a live seat that can hold the work, no closer reason
  6. person           nobody. it goes to a person with the ask written down

the owning department sits above a declared skill on purpose. a department is accountable for
its surface, so work touching that surface goes there when its seats can hold it, and a declared
skill then decides among seats that are equally placed. routing on skill alone would let a card
about payments settle in whichever seat happened to name the word.

the first five rungs are agents and each one is recorded on the answer, so a seat that was
not the first choice is visible to a reviewer rather than looking like a perfect fit. the
sixth is not a fallback an agent can absorb: it names the capability, writes the ask, and
hands it to the coordinator, because a crew that quietly does the wrong work is worse than a
crew that stops and says it does not have the seat.

two properties this file keeps, because they are the ones that matter:

  nothing is routed silently. every answer carries the rung and a sentence saying why, and
  `gaps()` names every card, part and capability that has no owner at all.

  the same inputs give the same answer. ties break on the lowest id, never on list order, so
  two dispatches over the same crew agree and a review can reproduce the decision.
"""

from __future__ import annotations

from typing import Any

from core.db import loads, now
from work.convergence import barrier

# the ladder, in order. each rung is a name and the sentence it stands for, so the answer can
# be read by a person without opening this file.
LADDER: tuple[tuple[str, str], ...] = (
    ("exact_role", "the seat's role is the role the work needs"),
    ("home_department", "the seat sits in the department that owns the surface"),
    ("skill", "the seat declares the capability by name"),
    ("capable_kind", "the seat's kind may hold this kind of work"),
    ("nearest", "a live seat that can hold the work, with no closer reason"),
)
PERSON = "person"
RUNGS = tuple(name for name, _ in LADDER) + (PERSON,)


def _text(value: Any) -> str:
    return str(value or "").strip().lower()


def _skills(row: dict) -> set[str]:
    return {_text(skill) for skill in (row.get("skills") or []) if _text(skill)}


def _may_hold(seat: dict, capability: str) -> bool:
    """whether a seat can be given this work at all. a frozen or off call seat cannot, and a
    seat that names a capability it does not have is not a candidate for it."""
    if seat.get("state", "live") != "live" or not seat.get("on_call", True):
        return False
    wanted = _text(capability)
    if not wanted:
        return True
    # a seat that declares no skills is general: it may hold anything, which is what keeps an
    # unlabelled crew dispatchable. a seat that does declare skills holds only those and its role,
    # so a doer who names "code" is not quietly handed a legal review
    if not _skills(seat):
        return True
    return wanted in _skills(seat) or wanted == _text(seat.get("role"))


def rung_for(seat: dict, capability: str, kind: str = "", home: str = "",
             surface_home: str = "") -> str:
    """which rung this seat answers on, or "" when it cannot hold the work.

    `home` is the department the seat sits in, `surface_home` the department that owns the
    surface the work touches. both are passed in so this stays a pure function.
    """
    if not _may_hold(seat, capability):
        return ""
    wanted = _text(capability)
    if wanted and _text(seat.get("role")) == wanted:
        return "exact_role"
    if surface_home and home and _text(home) == _text(surface_home):
        return "home_department"
    if wanted and wanted in _skills(seat):
        return "skill"
    if kind and _text(kind) in {_text(k) for k in (seat.get("kinds") or []) if _text(k)}:
        return "capable_kind"
    return "nearest"


def route(capability: str, seats: list[dict], kind: str = "", homes: dict[str, str] | None = None,
          surface_home: str = "", taken: set[str] | None = None,
          coordinator: str = "") -> dict:
    """the seat for this work, the rung it answered on, and what a person must decide if
    nobody can hold it.

    `taken` are seat ids already carrying a part of the same card, so two parts of one
    breakdown do not land on one seat. `coordinator` is who the ask goes to when the ladder
    runs out; when it is empty the ask still gets written, it just names no addressee.
    """
    homes = homes or {}
    skip = set(taken or ())
    ranked: list[tuple[int, str, dict, str]] = []
    for seat in seats:
        if str(seat.get("id") or "") in skip:
            continue
        rung = rung_for(seat, capability, kind=kind, home=homes.get(str(seat.get("id")), ""),
                        surface_home=surface_home)
        if not rung:
            continue
        ranked.append((RUNGS.index(rung), str(seat.get("id") or ""), seat, rung))
    if not ranked:
        return no_fit(capability, seats, kind=kind, surface_home=surface_home,
                      coordinator=coordinator)
    ranked.sort(key=lambda item: (item[0], item[1]))
    best_rank, best_id, best, rung = ranked[0]
    alternatives = [{"seat": item[1], "rung": item[3]} for item in ranked[1:]]
    return {
        "ok": True, "seat": best_id, "rung": rung,
        "because": f"{rung}: {dict(LADDER).get(rung, 'the nearest seat that can hold it')}",
        "alternatives": alternatives,
        # a fit below exact_role is still a fit, and saying so is the difference between a
        # considered choice and an accident
        "exact": rung == "exact_role",
    }


def no_fit(capability: str, seats: list[dict], kind: str = "", surface_home: str = "",
           coordinator: str = "") -> dict:
    """nobody can hold this. the answer is a person and an ask, never silence.

    the ask is written so whoever reads it can act without going back to the card: what work,
    what capability it needs, and the three things a person can do about it.
    """
    live = [seat for seat in seats if seat.get("state", "live") == "live" and seat.get("on_call", True)]
    reason = "no_live_seat" if not live else "no_seat_declares_the_capability"
    wanted = str(capability or "").strip()
    ask = (f"work needs {wanted or 'a seat with no capability named'}"
           f"{' on ' + surface_home if surface_home else ''}; "
           f"{len(live)} live seat(s) and none can hold it. "
           "a person decides: staff a seat for it, widen a seat's declared capabilities, "
           "or drop the card.")
    return {
        "ok": False, "why": reason, "rung": PERSON, "capability": wanted,
        "because": f"person: {ask}", "needs_person": True, "ask": ask,
        "coordinator": str(coordinator or ""), "exact": False, "alternatives": [],
    }


def gaps(cards: list[dict], seats: list[dict], parts: list[dict] | None = None,
         joins: list[dict] | None = None, at: float | None = None) -> dict:
    """what has no owner, named one by one.

    the sweep exists because every one of these is a card that looks fine on the board and is
    going nowhere: ready work with no assignee, a capability no live seat declares, a part of a
    breakdown nobody picked up, and a join that is past its deadline with lanes still silent.
    """
    moment = at if at is not None else 0.0
    orphans: list[dict] = []
    capabilities: dict[str, list[str]] = {}
    for card in cards:
        column = str(card.get("column") or "")
        if column not in {"ready", "in_progress", "review"}:
            continue
        if not str(card.get("assignee_agent_id") or "").strip():
            orphans.append({"kind": "unassigned_card", "id": card.get("id", ""),
                            "title": str(card.get("title") or ""),
                            "column": column,
                            "why": f"card in {column} with no assignee"})
        wanted = str(card.get("capability") or "").strip()
        if wanted and not any(_may_hold(seat, wanted) for seat in seats):
            capabilities.setdefault(wanted, []).append(str(card.get("id") or ""))
    for part in parts or []:
        if not str(part.get("assignee_agent_id") or "").strip():
            orphans.append({"kind": "unowned_part", "id": part.get("id", ""),
                            "parent": part.get("parent_id", ""),
                            "why": "a part of a breakdown nobody owns"})
    for join in joins or []:
        if str(join.get("status") or "open") != "open":
            continue
        deadline = join.get("deadline_at") or 0
        missing = list(join.get("missing") or [])
        if missing and deadline and moment and float(deadline) < moment:
            orphans.append({"kind": "silent_lane", "id": join.get("id", ""),
                            "missing": missing,
                            "why": f"join past its deadline with {len(missing)} silent lane(s)"})
    for capability, card_ids in capabilities.items():
        orphans.append({"kind": "capability_no_seat", "capability": capability,
                        "cards": card_ids,
                        "why": f"{len(card_ids)} card(s) need '{capability}' and no live seat "
                               "declares it"})
    return {"orphans": orphans, "count": len(orphans),
            "clean": not orphans,
            # the ladder itself travels with the report so whoever reads a gap sees what was
            # already tried before it was called a gap
            "ladder": [{"rung": name, "means": means} for name, means in LADDER]
                      + [{"rung": PERSON, "means": "a person decides; the ask is written down"}]}


# ---- the sweep, as a service reads it --------------------------------------
# the mark a card carries while it waits for a person. the prefix is the whole contract: the
# sweep parks a card under it, revives only cards carrying it, and never touches a card blocked
# for any other reason, so a crew's own blocks are not disturbed
PARKED = "needs_a_person"


class RoutingService:
    """the crew's ladder, its no-fit asks, and the sweep that names what has no owner.

    the pure functions above answer one card; this answers "what is going unowned in this crew
    right now", which is the question a person asks when work has quietly stopped moving.

    it also closes the loop the ask opens. a no-fit answer used to end at the http response: the
    card stayed in ready looking healthy, every tick asked the same question again, and nothing
    told a person. now the sweep parks such a card in blocked under `needs_a_person:`, which takes
    it out of the dispatch queue and out of the silence watchdog's view, and revives it the moment
    a seat that can hold it exists, so work does not rot behind a question nobody answered.
    """

    def __init__(self, store: Any, axis: Any = None, departments: Any = None, kanban: Any = None):
        self.store = store
        self.axis = axis
        self.departments = departments
        self.kanban = kanban

    def ladder(self) -> list[dict]:
        return [{"rung": name, "means": means} for name, means in LADDER] + [
            {"rung": PERSON, "means": "a person decides; the ask is written down"}]

    def _seats(self, team_id: str) -> list[dict]:
        rows = self.store.query(
            """select id, name, role, skills, seat_state from agents
               where team_id = ? order by id""", (team_id,))
        return [{"id": row["id"], "name": row["name"], "role": row["role"],
                 "skills": loads(row["skills"], []), "state": row["seat_state"]} for row in rows]

    def _homes(self, team_id: str) -> dict[str, str]:
        rows = self.store.query(
            """select m.agent_id, m.department_id from department_members m
               join departments d on d.id = m.department_id where d.team_id = ?""", (team_id,))
        return {row["agent_id"]: row["department_id"] for row in rows}

    def explain(self, team_id: str, capability: str = "", kind: str = "",
                surface: str = "") -> dict:
        """what the ladder would do with this work, and who it would ask if nobody fits.

        this is the read a person makes before staffing a card: it names the seat, the rung and,
        when there is no seat, the exact ask that would go out.
        """
        seats = self._seats(team_id)
        surface_home = ""
        if surface and self.axis is not None:
            owner = self.axis.owner_of(team_id, surface)
            surface_home = (owner or {}).get("owner_department_id", "") or ""
        coordinator = self._coordinator(team_id)
        outcome = route(capability, seats, kind=kind, homes=self._homes(team_id),
                        surface_home=surface_home, coordinator=coordinator)
        outcome["capability"] = capability
        outcome["surface_home"] = surface_home
        outcome["seats"] = len(seats)
        return outcome

    def _coordinator(self, team_id: str) -> str:
        row = self.store.one(
            """select coordinator_agent_id from departments where team_id = ?
               and coordinator_agent_id != '' order by created_date limit 1""", (team_id,))
        return row["coordinator_agent_id"] if row else ""

    def park(self, team_id: str, at: float | None = None) -> list[dict]:
        """move every ready card nobody can hold into blocked, with the ask on the card.

        a crew with no live seat at all parks nothing: the crew is the problem, not each card, and
        blocking forty cards because nobody has been hired yet is noise rather than a report.
        """
        if self.kanban is None:
            return []
        seats = self._seats(team_id)
        if not any(seat["state"] == "live" for seat in seats):
            return []
        homes = self._homes(team_id)
        parked: list[dict] = []
        for card in self._cards(team_id, ("ready",)):
            answer = route(card["capability"], seats, homes=homes,
                           coordinator=self._coordinator(team_id))
            if answer["ok"]:
                continue
            reason = f"{PARKED}: {card['capability'] or 'any seat'} :: {answer['ask']}"[:500]
            self.kanban.move(card["id"], "blocked", actor="system", note=answer["ask"],
                             evidence="")
            with self.store.tx() as conn:
                conn.execute("update tasks set blocked_reason = ? where id = ?",
                             (reason, card["id"]))
            parked.append({"task_id": card["id"], "title": card["title"],
                           "capability": card["capability"], "why": answer["why"],
                           "ask": answer["ask"]})
        return parked

    def revive(self, team_id: str, at: float | None = None) -> list[dict]:
        """put back the cards a person's fix has answered: a seat now holds what it could not.

        only cards carrying the mark are touched, so a card blocked for a real dependency stays
        where its owner put it.
        """
        if self.kanban is None:
            return []
        seats = self._seats(team_id)
        homes = self._homes(team_id)
        revived: list[dict] = []
        for card in self._cards(team_id, ("blocked",), parked=True):
            answer = route(card["capability"], seats, homes=homes)
            if not answer["ok"]:
                continue
            with self.store.tx() as conn:
                conn.execute("update tasks set blocked_reason = '' where id = ?", (card["id"],))
            self.kanban.move(card["id"], "ready", actor="system",
                             note=f"a seat can hold it now ({answer['rung']})", evidence="")
            revived.append({"task_id": card["id"], "title": card["title"],
                            "capability": card["capability"], "seat": answer["seat"],
                            "rung": answer["rung"]})
        return revived

    def sweep(self, team_id: str, at: float | None = None) -> dict:
        """one call for the crew sweep: revive what is now staffable, park what is not, report."""
        revived = self.revive(team_id, at=at)
        parked = self.park(team_id, at=at)
        report = self.gaps(team_id, at=at)
        report["parked"] = parked
        report["revived"] = revived
        return report

    def _cards(self, team_id: str, columns: tuple[str, ...], parked: bool = False) -> list[dict]:
        marks = ", ".join("?" for _ in columns)
        rows = self.store.query(
            f"""select id, title, column_name, assignee_agent_id, blocked_reason, payload
                from tasks where team_id = ? and column_name in ({marks}) order by id""",
            (team_id, *columns))
        cards = []
        for row in rows:
            reason = str(row["blocked_reason"] or "")
            if parked and not reason.startswith(PARKED):
                continue
            cards.append({"id": row["id"], "title": row["title"],
                          "capability": capability_of(loads(row["payload"], {}) or {})})
        return cards

    def gaps(self, team_id: str, at: float | None = None) -> dict:
        """every card, lane and capability in this crew that has no owner, named one by one."""
        moment = now() if at is None else at
        cards = [{"id": row["id"], "column": row["column_name"],
                  "assignee_agent_id": row["assignee_agent_id"],
                  "capability": capability_of(loads(row["payload"], {}) or {})}
                 for row in self.store.query(
                     """select id, column_name, assignee_agent_id, payload from tasks
                        where team_id = ? and column_name in ('ready','in_progress','review')""",
                     (team_id,))]
        joins = []
        for row in self.store.query(
                "select * from convergences where team_id = ? and status = 'open'", (team_id,)):
            plan = {"partitions": loads(row["partitions"], {}), "reports": loads(row["reports"], []),
                    "join": row["join_rule"], "quorum": row["quorum"]}
            reading = barrier(plan)
            joins.append({"id": row["id"], "status": row["status"],
                          "deadline_at": row["deadline"], "missing": reading["missing"]})
        seats = self._seats(team_id)
        report = gaps(cards, seats, joins=joins, at=moment)
        if not any(seat["state"] == "live" for seat in seats):
            # named once, at the level it belongs to, instead of once per card that cannot run
            report["orphans"].insert(0, {
                "kind": "no_live_seats",
                "why": f"{len(seats)} seat(s) in this crew and none of them live: nothing can be "
                       "dispatched until a seat is thawed or staffed",
            })
            report["count"] = len(report["orphans"])
            report["clean"] = False
        for card in self._cards(team_id, ("blocked",), parked=True):
            report["orphans"].append({
                "kind": "parked_for_person", "id": card["id"], "title": card["title"],
                "capability": card["capability"],
                "why": f"parked waiting on a person: {card['capability'] or 'any seat'}",
            })
        report["count"] = len(report["orphans"])
        report["clean"] = not report["orphans"]
        return report


def capability_of(payload: dict) -> str:
    """what a card needs, from the card's own payload: its declared slice, else its first
    required skill. the same reading `work/dispatch.py` uses, kept here so the sweep and the
    dispatch cannot disagree about what a card is asking for."""
    if payload.get("slice"):
        return str(payload["slice"])
    skills = payload.get("required_skills") or []
    return str(sorted(skills)[0]) if skills else ""
