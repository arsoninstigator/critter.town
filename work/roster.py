"""who is on the work, and what each of them is told.

two questions were being answered by accident. the first is who a task gets: dispatch
picked the best-scoring agent, which answers "who is free and close enough" and not "who
does this task need". the second is what each of them reads: the slicer honoured whatever
slices an agent had enabled, so a reviewer could be handed the doer's lessons and a lane
could be handed the whole board.

so formation is a decision table too, over the same signals the topology layer reads, and
it answers in seats: a role, the slices that role is entitled to, and one sentence saying
why the seat exists. it never creates an agent and never edits a profile. it says what the
work needs, and the gap between that and the crew is the thing a person fixes.

one rule is not negotiable: a seat is entitled to the slices its role needs, and a crew
may narrow that and never widen it. the reviewer is the case that matters, because a
reviewer who has read the doer's reasoning is not reviewing, it is agreeing.
"""

from __future__ import annotations

from agents.context import SLICES
from core.errors import ValidationError
from work import routing, topology
from agents import archetypes, external

# role -> the slices that role is entitled to. absence is a decision: a reviewer is not
# entitled to `lessons` (the doer's own teaching) or `inbox` (other people's requests).
ROLE_SLICES: dict[str, tuple[str, ...]] = {
    "doer": ("intent", "skills", "knowledge", "lessons", "task", "failures"),
    "reviewer": ("task", "board", "failures"),
    "integrator": ("task", "board", "knowledge"),
    "researcher": ("intent", "skills", "knowledge", "task", "inbox"),
    "synthesizer": ("knowledge", "task", "lessons"),
    "sampler": ("task", "board"),
}

# shape -> the seats it needs, in the order they are filled
SHAPE_SEATS: dict[str, tuple[str, ...]] = {
    "solo": ("doer",),
    "harness": ("doer", "reviewer"),
    "research": ("researcher", "synthesizer"),
    "factory": ("doer", "sampler"),
    "orchestration": ("doer", "integrator"),
}

ROLES = tuple(ROLE_SLICES)


def seats_for(shape: str, parts: int = 1) -> tuple[str, ...]:
    """the roles a shape needs, with the doer repeated once per independent part.

    `parts` is only meaningful for orchestration, where each independent part gets its own
    doer and the integrator joins what they report. capping it here keeps a caller from
    turning one card into a hundred lanes by accident.
    """
    if shape not in SHAPE_SEATS:
        raise ValidationError(f"unknown shape '{shape}'", shapes=sorted(SHAPE_SEATS))
    roles = list(SHAPE_SEATS[shape])
    if shape == "orchestration":
        lanes = max(1, min(int(parts), 8))
        roles = ["doer"] * lanes + ["integrator"]
    return tuple(roles)


def slices_for(role: str, granted: list[str] | None = None) -> dict:
    """what a seat is entitled to, narrowed by what the crew actually enabled.

    `granted` is the agent's own enabled slices. the intersection is what it reads, and
    what falls out is reported rather than dropped: a seat missing a slice it needs is a
    seat that will do the job blind, and that is worth a name.
    """
    if role not in ROLE_SLICES:
        raise ValidationError(f"unknown role '{role}'", roles=list(ROLES))
    entitled = list(ROLE_SLICES[role])
    if granted is None:
        return {"entitled": entitled, "granted": entitled, "withheld": []}
    allowed = [name for name in entitled if name in set(granted)]
    withheld = [name for name in entitled if name not in set(allowed)]
    return {"entitled": entitled, "granted": allowed, "withheld": withheld}


def form(signals: dict, agents: list[dict] | None = None, parts: int = 1) -> dict:
    """the roster for a task: seats, slices, and the reason each seat exists.

    deterministic on purpose, and it fails closed the same way topology does: an
    incomplete signal set returns no seats and names what is missing, because a roster
    invented from a guess is a crew spending a day on the wrong question.
    """
    decision = topology.choose(signals)
    if decision["problems"]:
        return {"seats": [], "because": "signals_incomplete", "problems": decision["problems"],
                "gaps": [], "decided": False, "staffed": False,
                "shape": decision["structure"], "gate": decision["gate"]}
    shape = decision["structure"]
    roles = seats_for(shape, parts)
    crew = list(agents or [])
    seats: list[dict] = []
    problems: list[str] = []
    gaps: list[str] = []
    # seats are filled best fit first, not left to right. a greedy pass in seat order lets an
    # unlabelled seat (which may hold anything) take the seat that a declared skill was needed for,
    # leaving the specialist nowhere to go. so each round takes the seat whose best available fit is
    # best, then the one fewest seats can fill, so an exact match is never spent where there was an
    # alternative. ties fall back to seat order, which keeps the whole thing reproducible.
    filled: dict[int, dict | None] = {}
    pending = list(enumerate(roles))
    while pending:
        scored = []
        for index, role in pending:
            taken = [str(seat.get("id") or "") for seat in filled.values() if seat]
            candidates = _candidates_for(crew, role, taken)
            if not candidates:
                scored.append((len(routing.RUNGS), 0, index, role, None))
                continue
            best = min(routing.RUNGS.index(routing.rung_for(_as_seat(agent), role))
                       for agent in candidates)
            scored.append((best, len(candidates), index, role, candidates))
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        _, _, index, role, candidates = scored[0]
        pending = [(i, r) for i, r in pending if i != index]
        match = None
        if candidates:
            taken = [str(seat.get("id") or "") for seat in filled.values() if seat]
            match = _pick(crew, role, taken=taken)
        filled[index] = match

    for index, role in enumerate(roles):
        match = filled.get(index)
        granted = match.get("context") if match else None
        slices = slices_for(role, granted if isinstance(granted, list) else None)
        if match is not None:
            # the agent's kind is a second ceiling under the role's entitlement, so a
            # research agent in a doer seat still cannot be handed the board
            kind = match.get("kind") or "general"
            capped = archetypes.slices_for(kind, role, slices["granted"])
            slices = {"granted": capped,
                      "withheld": [name for name in slices["granted"] if name not in capped]}
        if not slices["granted"]:
            problems.append(f"seat_cannot_be_told_anything:{role}")
        seats.append({
            "role": role,
            "index": index,
            "agent_id": (match or {}).get("id", ""),
            "agent": (match or {}).get("name", ""),
            "slices": slices["granted"],
            "withheld": slices["withheld"],
            "kind": (match or {}).get("kind", ""),
            "rung": (match or {}).get("rung", ""),
            "why": _why(role, shape, bool(match)),
        })
        if match is None:
            gaps.append(f"no_agent_for_role:{role}")
    if shape in {"harness", "factory"} and len(crew) < 2:
        problems.append("a_review_seat_needs_a_second_agent")
    if shape == "orchestration" and len(crew) < 2:
        problems.append("orchestration_needs_two_agents")
    return {"shape": shape, "because": decision["because"], "seats": seats,
            "gate": decision["gate"], "gate_because": decision["gate_because"],
            "problems": problems, "gaps": gaps,
            # decided is about the shape; staffed is about the crew. a roster can be a
            # correct answer with nobody in it yet, and the two must not be confused
            "decided": not problems, "staffed": not problems and not gaps}


def _candidates_for(agents: list[dict], role: str, taken: list[str]) -> list[dict]:
    """every agent that may fill this role at all, before any ordering. the hard ceilings live
    here (a kind that cannot fill the seat, a worker we do not run that may not judge) so the
    ordering in `form` and the choice in `_pick` cannot disagree about who is eligible."""
    free = [a for a in agents if a.get("id") not in taken]
    free = [a for a in free if archetypes.may_fill(a.get("kind") or "general", role)[0]]
    free = [a for a in free if external.may_hold(a, role)["ok"]]
    # and the ladder decides who can hold the role at all: a labelled seat holds only the roles it
    # names, an unlabelled one holds anything. the same rule dispatch uses, so a roster cannot offer
    # a seat that dispatch would refuse
    return [a for a in free if routing.rung_for(_as_seat(a), role)]


def _pick(agents: list[dict], role: str, taken: list[str]) -> dict | None:
    """the agent for a role: by declared role first, then by skill, then anybody free.

    the order matters, and it is stated here rather than left to a score: a crew's own
    labelling should beat a keyword, and a keyword should beat an accident.
    """
    # a kind that cannot fill this seat is not a candidate, whatever its skills say, and a worker
    # we do not run may hold work but may not judge it
    free = _candidates_for(agents, role, taken)
    if not free:
        return None
    # the order is the ladder in `work/routing.py`, so a seat picked here and a card dispatched
    # there are chosen by the same rule: role, then skill, then home department, then kind, then
    # the nearest seat that can hold it. `rung` is written on the seat so a roster shows which
    # one answered rather than leaving "why this person" to a reader's guess.
    outcome = routing.route(role, [_as_seat(agent) for agent in free],
                            homes={str(a.get("id")): str(a.get("department_id") or "") for a in free},
                            surface_home="")
    if not outcome["ok"]:
        return None
    chosen = next(agent for agent in free if str(agent.get("id")) == outcome["seat"])
    chosen = dict(chosen)
    chosen["rung"] = outcome["rung"]
    chosen["rung_because"] = outcome["because"]
    return chosen


def _as_seat(agent: dict) -> dict:
    """an agent row read as a seat, which is what the ladder routes over."""
    return {"id": str(agent.get("id") or ""), "role": agent.get("role", ""),
            "skills": list(agent.get("skills") or []), "state": "live", "on_call": True,
            "kinds": [agent.get("kind") or "general"]}


def _why(role: str, shape: str, matched: bool) -> str:
    reasons = {
        "doer": f"the {shape} shape needs the work done once, in one place",
        "reviewer": "the gate needs someone who did not do the work",
        "integrator": "the lanes report to one seat that joins them",
        "researcher": "an open question needs someone whose job is finding out",
        "synthesizer": "the findings need one voice that keeps the disagreement",
        "sampler": "a batch is reviewed by sample, not by reading every item",
    }
    why = reasons.get(role, f"{role} for a {shape}")
    return why if matched else why + ", and nobody in the crew fills it"


def check_seat(seat: dict, granted: list[str] | None = None) -> list[str]:
    """invariants a seat has to hold, checked after the fact as well as at formation."""
    problems: list[str] = []
    if seat.get("role") not in ROLE_SLICES:
        problems.append(f"unknown_role:{seat.get('role')}")
        return problems
    entitled = set(ROLE_SLICES[seat["role"]])
    for name in seat.get("slices") or []:
        if name not in SLICES:
            problems.append(f"unknown_slice:{name}")
        elif name not in entitled:
            problems.append(f"slice_not_entitled:{seat['role']}:{name}")
    if granted is not None:
        for name in seat.get("slices") or []:
            if name not in set(granted):
                problems.append(f"slice_not_enabled:{name}")
    if not seat.get("slices"):
        problems.append(f"seat_has_no_slices:{seat.get('role')}")
    return problems
